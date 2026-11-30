"""Versioned public campaign and digest-addressed ecosystem-map feed client."""

import asyncio
import hashlib
import json
import logging
import os
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urljoin, urlsplit

import httpx
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SerializerFunctionWrapHandler,
    TypeAdapter,
    field_validator,
    model_serializer,
    model_validator,
)

from bitcast_x.campaign_urls import (
    CAMPAIGN_FEED_URL,
    LEGACY_CAMPAIGN_FEED_URL,
    RETIRED_V4_CAMPAIGN_FEED_URL,
    RETIRED_V5_CAMPAIGN_FEED_URL,
)
from bitcast_x.errors import ProtocolError
from bitcast_x.http import read_bounded
from bitcast_x.protocol import CampaignAccess

if TYPE_CHECKING:
    from bitcast_x.config import Settings

LOGGER = logging.getLogger(__name__)

# Settlement waits this many blocks (3 hours) past a campaign's settlement block for
# evidence a provider could not return, so a temporary outage cannot make validators
# freeze different results. A waiting campaign is left out of weights; the others keep emitting.
EVIDENCE_GRACE_BLOCKS = 900

# Campaign opening time, not validator wall clock, fixes scoring through recovery/replay.
# Delete the live handle scorer after the last pre-cutover campaign finalizes, preserving
# finalized state/backups and pinned legacy code plus original inputs for historical rebuilds.
X_ID_SCORING_CUTOVER = datetime(2026, 11, 16, tzinfo=UTC)


def uses_x_id_scoring(campaign: "CampaignRecord") -> bool:
    """Select immutable-identity scoring without changing the public feed."""
    return campaign.opens_at >= X_ID_SCORING_CUTOVER


# Campaigns opening from this time draw the featured tweet only from tweets in the engagement
# band. Earlier campaigns keep the views-only draw, so their frozen or pending featured selections
# are republished exactly as they were made. Validators must run the band before this time.
FEATURED_ENGAGEMENT_BAND_CUTOVER = datetime(2026, 12, 2, tzinfo=UTC)


def uses_featured_engagement_band(campaign: "CampaignRecord") -> bool:
    """Select the engagement-band featured draw from the campaign's opening time."""
    return campaign.opens_at >= FEATURED_ENGAGEMENT_BAND_CUTOVER


class SocialAccount(BaseModel):
    """Time-frozen influence entry used by v2-compatible engagement scoring."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    x_id: str = Field(pattern=r"^[0-9]+$")
    username: str = Field(min_length=1, max_length=15)
    influence: float = Field(ge=0)
    followers_count: int = Field(default=0, ge=0)


class RelationshipEdge(BaseModel):
    """Sparse cumulative interaction score for cabal protection."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source_username: str = Field(min_length=1, max_length=15)
    target_username: str = Field(min_length=1, max_length=15)
    score: float = Field(gt=0)


class EcosystemMap(BaseModel):
    """One public ecosystem eligibility map referenced by campaigns."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    ecosystem_id: str = Field(min_length=1, max_length=128)
    name: str = Field(min_length=1, max_length=256)
    eligible_creator_x_ids: tuple[str, ...]
    updated_at: datetime
    accounts: tuple[SocialAccount, ...] = ()
    relationships: tuple[RelationshipEdge, ...] = ()

    @field_validator("updated_at")
    @classmethod
    def normalize_updated_at(cls, value: datetime) -> datetime:
        """Require a timezone-aware map activation timestamp."""

        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("ecosystem updated_at must be timezone-aware")
        return value.astimezone(UTC)

    @field_validator("eligible_creator_x_ids")
    @classmethod
    def validate_eligible_ids(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """Reject mutable-handle identifiers and ambiguous duplicates."""

        if any(not item.isdigit() for item in value):
            raise ValueError("eligible creators must use immutable numeric X IDs")
        if len(set(value)) != len(value):
            raise ValueError("eligible creator X IDs must be unique")
        return value

    @model_validator(mode="after")
    def validate_graph_entries(self) -> "EcosystemMap":
        """Require unique accounts and relationship endpoints present in the map."""

        x_ids = [item.x_id for item in self.accounts]
        usernames = [item.username.lower() for item in self.accounts]
        if len(set(x_ids)) != len(x_ids) or len(set(usernames)) != len(usernames):
            raise ValueError("ecosystem accounts must have unique X IDs and usernames")
        known = set(usernames)
        if any(
            edge.source_username.lower() not in known or edge.target_username.lower() not in known
            for edge in self.relationships
        ):
            raise ValueError("relationship endpoints must exist in ecosystem accounts")
        return self


class CampaignRecord(BaseModel):
    """Public campaign opportunity and its consensus access fields."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    access: CampaignAccess
    display: str = Field(min_length=1, max_length=512)
    brief: str = Field(min_length=1, max_length=20_000)
    pools: tuple[str, ...] = Field(min_length=1)
    opens_at: datetime
    closes_at: datetime
    reward_pool_usd: str
    required_terms: tuple[str, ...] = ()
    tag: str | None = Field(default=None, min_length=1, max_length=256)
    quoted_tweet_id: str | None = Field(default=None, pattern=r"^[0-9]+$")
    required_link: str | None = Field(default=None, min_length=1, max_length=255, pattern=r"^\S+$")
    inclusion_keywords: tuple[str, ...] = ()
    prompt_version: Literal[1, 2, 5, 6] = 1
    max_tweets_per_creator: int | None = Field(default=None, ge=1)
    max_members: int | None = Field(default=None, ge=1)
    client_whitelist: tuple[str, ...] | None = Field(default=None, min_length=1)
    cap: float | None = Field(default=None, gt=0, le=1)
    emission_start_block: int | None = Field(default=None, ge=0)
    emission_end_block: int | None = Field(default=None, ge=0)

    @model_serializer(mode="wrap")
    def omit_absent_optional_rules(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """Preserve stored contracts and cache keys for campaigns predating these rules."""

        serialized: dict[str, Any] = handler(self)
        if self.required_link is None:
            serialized.pop("required_link", None)
        if self.client_whitelist is None:
            serialized.pop("client_whitelist", None)
        return serialized

    @field_validator("client_whitelist")
    @classmethod
    def validate_client_whitelist(cls, value: tuple[str, ...] | None) -> tuple[str, ...] | None:
        """Require the client's chosen creators as unique immutable numeric X IDs."""

        if value is None:
            return None
        if any(not item.isdigit() for item in value):
            raise ValueError("client_whitelist must use immutable numeric X IDs")
        if len(set(value)) != len(value):
            raise ValueError("client_whitelist X IDs must be unique")
        return value

    @model_validator(mode="before")
    @classmethod
    def reject_removed_language_filter(cls, value: Any) -> Any:
        """Reject language filters while tolerating old serialized null placeholders."""

        if not isinstance(value, dict) or "language" not in value:
            return value
        if value["language"] is not None:
            raise ValueError("campaign language filters are not supported")
        normalized = dict(value)
        normalized.pop("language")
        return normalized

    @field_validator("pools", mode="before")
    @classmethod
    def validate_pools(cls, value: object) -> tuple[str, ...]:
        if not isinstance(value, (list, tuple)):
            raise ValueError("campaign pools must be a list")
        normalized = tuple(pool.strip() for pool in value)
        if any(not pool for pool in normalized):
            raise ValueError("campaign pools cannot be blank")
        if len(set(normalized)) != len(normalized):
            raise ValueError("campaign pools must be unique")
        return normalized

    @property
    def primary_pool(self) -> str:
        """Return the first configured pool, used when no specific pool is requested."""
        return self.pools[0]

    @field_validator("opens_at", "closes_at")
    @classmethod
    def normalize_campaign_time(cls, value: datetime) -> datetime:
        """Require timezone-aware campaign windows and normalize them to UTC."""

        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("campaign timestamps must be timezone-aware")
        return value.astimezone(UTC)

    @field_validator("reward_pool_usd")
    @classmethod
    def validate_reward_pool(cls, value: str) -> str:
        """Require a finite positive campaign floor without changing its wire string."""

        try:
            amount = Decimal(value)
        except InvalidOperation as exc:
            raise ValueError("reward_pool_usd must be numeric") from exc
        if not amount.is_finite() or amount <= 0:
            raise ValueError("reward_pool_usd must be finite and positive")
        return value

    @field_validator("required_terms", "inclusion_keywords")
    @classmethod
    def validate_content_terms(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """Reject blank or duplicate campaign content terms."""

        stripped = tuple(item.strip() for item in value)
        if any(not item for item in stripped):
            raise ValueError("campaign content terms cannot be blank")
        if len({item.casefold() for item in stripped}) != len(stripped):
            raise ValueError("campaign content terms must be unique")
        return stripped

    @model_validator(mode="after")
    def validate_windows(self) -> "CampaignRecord":
        """Require coherent campaign dates and paired emission-block bounds."""

        if self.opens_at >= self.closes_at:
            raise ValueError("campaign opens_at must precede closes_at")
        if (self.emission_start_block is None) != (self.emission_end_block is None):
            raise ValueError("campaign emission block bounds must be supplied together")
        if (
            self.emission_start_block is not None
            and self.emission_end_block is not None
            and self.emission_start_block > self.emission_end_block
        ):
            raise ValueError("campaign emission_start_block cannot exceed emission_end_block")
        if (
            self.emission_start_block is not None
            and self.emission_start_block <= self.access.scoring_close_block
        ):
            raise ValueError("campaign emission must begin after scoring_close_block")
        return self

    @property
    def settlement_block(self) -> int:
        """First block at which validators reconcile and freeze final results."""

        if self.emission_start_block is not None:
            return self.emission_start_block
        return self.access.scoring_close_block

    def evidence_grace_ended(self, block: int) -> bool:
        """Whether settlement at ``block`` stops waiting for unavailable evidence."""

        return block >= self.settlement_block + EVIDENCE_GRACE_BLOCKS


class CampaignFeed(BaseModel):
    """Immutable campaign snapshot with its ecosystem maps resolved."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    snapshot_id: str = Field(min_length=1, max_length=256)
    published_at: datetime
    campaigns: tuple[CampaignRecord, ...]
    ecosystem_maps: tuple[EcosystemMap, ...]

    @field_validator("published_at")
    @classmethod
    def normalize_published_at(cls, value: datetime) -> datetime:
        """Require a timezone-aware feed publication timestamp."""

        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("feed published_at must be timezone-aware")
        return value.astimezone(UTC)

    @model_validator(mode="after")
    def validate_snapshot_uniqueness(self) -> "CampaignFeed":
        """Reject ambiguous duplicate campaign IDs or map activation versions."""

        campaign_ids = [item.access.campaign_id for item in self.campaigns]
        if len(set(campaign_ids)) != len(campaign_ids):
            raise ValueError("campaign IDs must be unique within a feed snapshot")
        map_versions = [(item.ecosystem_id, item.updated_at) for item in self.ecosystem_maps]
        if len(set(map_versions)) != len(map_versions):
            raise ValueError("ecosystem map versions must be unique within a feed snapshot")
        return self


class EcosystemMapReference(BaseModel):
    """Immutable pointer to one separately downloadable ecosystem map."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    ecosystem_id: str = Field(min_length=1, max_length=128)
    run_id: int = Field(ge=1)
    updated_at: datetime
    digest: str = Field(pattern=r"^sha256-[0-9a-f]{64}$")
    path: str = Field(pattern=r"^/api/v2/public/x/ecosystem-maps/")
    size_bytes: int = Field(ge=1)

    @field_validator("updated_at")
    @classmethod
    def normalize_updated_at(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("ecosystem map reference timestamp must be timezone-aware")
        return value.astimezone(UTC)


class CampaignManifest(BaseModel):
    """Small protocol-v6 index whose maps are fetched only when needed."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    protocol_version: Literal[6] = Field(default=6, frozen=True)
    snapshot_id: str = Field(min_length=1, max_length=256)
    published_at: datetime
    campaigns: tuple[CampaignRecord, ...]
    ecosystem_maps: tuple[EcosystemMapReference, ...]

    @field_validator("published_at")
    @classmethod
    def normalize_published_at(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("manifest published_at must be timezone-aware")
        return value.astimezone(UTC)

    @model_validator(mode="after")
    def validate_uniqueness(self) -> "CampaignManifest":
        campaign_ids = [item.access.campaign_id for item in self.campaigns]
        if len(set(campaign_ids)) != len(campaign_ids):
            raise ValueError("campaign IDs must be unique within a manifest")
        identities = [(item.ecosystem_id, item.run_id) for item in self.ecosystem_maps]
        if len(set(identities)) != len(identities):
            raise ValueError("ecosystem map references must be unique")
        if any(
            item.max_members is None and item.client_whitelist is None for item in self.campaigns
        ):
            raise ValueError("manifest v6 campaigns must define max_members or client_whitelist")
        return self


class _ManifestCache(BaseModel):
    """The last downloaded manifest, as any release cached it, with its ETag."""

    url: str
    etag: str | None = None
    manifest: dict[str, Any]


class _ManifestMapReferences(BaseModel):
    """The map references of a cached manifest of any protocol version."""

    ecosystem_maps: tuple[EcosystemMapReference, ...] = ()


class _EcosystemMapBinding(BaseModel):
    """First digest accepted for an immutable ecosystem/run identity."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    ecosystem_id: str = Field(min_length=1, max_length=128)
    run_id: int = Field(ge=1)
    digest: str = Field(pattern=r"^sha256-[0-9a-f]{64}$")


class _EcosystemMapBindings(BaseModel):
    """Versioned durable validator record of accepted map identities."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Literal[1] = 1
    maps: tuple[_EcosystemMapBinding, ...] = ()

    @model_validator(mode="after")
    def validate_uniqueness(self) -> "_EcosystemMapBindings":
        identities = [(item.ecosystem_id, item.run_id) for item in self.maps]
        if len(set(identities)) != len(identities):
            raise ValueError("ecosystem map bindings must have unique identities")
        return self


def ecosystem_map_at(
    feed: CampaignFeed,
    ecosystem_id: str,
    timestamp: datetime,
) -> EcosystemMap | None:
    """Return the latest ecosystem map that was public at ``timestamp``."""

    candidates = (
        item
        for item in feed.ecosystem_maps
        if item.ecosystem_id == ecosystem_id and item.updated_at <= timestamp
    )
    return max(candidates, key=lambda item: item.updated_at, default=None)


def ecosystem_maps_for_campaign(
    feed: CampaignFeed,
    campaign: CampaignRecord,
) -> tuple[EcosystemMap, ...]:
    """Return every ecosystem map whose active interval overlaps the campaign."""

    relevant: list[EcosystemMap] = []
    for pool in campaign.pools:
        maps = sorted(
            (item for item in feed.ecosystem_maps if item.ecosystem_id == pool),
            key=lambda item: item.updated_at,
        )
        relevant.extend(
            item
            for index, item in enumerate(maps)
            if item.updated_at <= campaign.closes_at
            and (index + 1 == len(maps) or maps[index + 1].updated_at >= campaign.opens_at)
        )
    return tuple(relevant)


def eligible_creator_ids_in_map(
    ecosystem: EcosystemMap,
    max_members: int | None,
) -> frozenset[str]:
    """Return the explicit eligible set, optionally limited to deterministic top-N rank."""
    explicit = frozenset(ecosystem.eligible_creator_x_ids)
    if max_members is None:
        return explicit
    ranked = sorted(
        (account for account in ecosystem.accounts if account.x_id in explicit),
        key=lambda account: (-account.influence, int(account.x_id)),
    )
    return frozenset(account.x_id for account in ranked[:max_members])


def eligible_creator_ids_for_campaign(
    feed: CampaignFeed,
    campaign: CampaignRecord,
    *,
    ecosystem_id: str | None = None,
) -> frozenset[str]:
    """Return the creators who may earn from the campaign.

    Pool eligibility unions the top-ranked creator IDs from every map active during the
    campaign. A client whitelist narrows that set, or replaces it when the campaign has no
    ``max_members`` cutoff; the campaign's pools then only supply scoring influence.
    """

    whitelist = campaign.client_whitelist
    if whitelist is not None and campaign.max_members is None:
        return frozenset(whitelist)
    ranked = frozenset(
        creator_x_id
        for ecosystem in ecosystem_maps_for_campaign(feed, campaign)
        if ecosystem_id is None or ecosystem.ecosystem_id == ecosystem_id
        for creator_x_id in eligible_creator_ids_in_map(ecosystem, campaign.max_members)
    )
    return ranked if whitelist is None else ranked.intersection(whitelist)


def considered_accounts_for_campaign(
    feed: CampaignFeed,
    campaign: CampaignRecord,
    *,
    ecosystem_id: str | None = None,
    stale_decay: float = 0.5,
) -> tuple[dict[str, float], EcosystemMap]:
    """Legacy handle influence; retain for pre-cutover campaign recovery and replay."""
    return _considered_accounts(
        feed, campaign, ecosystem_id=ecosystem_id, stale_decay=stale_decay, by_id=False
    )


def considered_account_ids_for_campaign(
    feed: CampaignFeed,
    campaign: CampaignRecord,
    *,
    ecosystem_id: str | None = None,
    stale_decay: float = 0.5,
) -> tuple[dict[str, float], EcosystemMap]:
    """Merge map influence by immutable ID; a rename never creates another account."""
    return _considered_accounts(
        feed, campaign, ecosystem_id=ecosystem_id, stale_decay=stale_decay, by_id=True
    )


def _considered_accounts(
    feed: CampaignFeed,
    campaign: CampaignRecord,
    *,
    ecosystem_id: str | None,
    stale_decay: float,
    by_id: bool,
) -> tuple[dict[str, float], EcosystemMap]:
    """Reproduce v2's latest-full / dropped-account-decayed influence map."""

    selected_pool = ecosystem_id or campaign.primary_pool
    if selected_pool not in campaign.pools:
        raise ValueError(f"pool {selected_pool} is not configured for the campaign")
    maps = tuple(
        item
        for item in ecosystem_maps_for_campaign(feed, campaign)
        if item.ecosystem_id == selected_pool
    )
    if not maps:
        raise ValueError(f"campaign {campaign.access.campaign_id} has no ecosystem maps")
    latest = maps[-1]
    considered = {
        (account.x_id if by_id else account.username.casefold()): account.influence
        for account in latest.accounts
    }
    older_scores: dict[str, float] = {}
    for ecosystem in maps[:-1]:
        for account in ecosystem.accounts:
            older_scores[account.x_id if by_id else account.username.casefold()] = account.influence
    for username, influence in older_scores.items():
        considered.setdefault(username, influence * stale_decay)
    return considered, latest


class CampaignFeedClient:
    """Fetch a bounded manifest and cache immutable maps by verified digest."""

    def __init__(
        self,
        url: str,
        *,
        cache_path: Path,
        timeout: float = 15.0,
        max_response_bytes: int = 2_000_000,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        normalized_url = url.rstrip("/")
        # Explicit retired public endpoints must read the current manifest.
        self.url = (
            CAMPAIGN_FEED_URL
            if normalized_url
            in {
                LEGACY_CAMPAIGN_FEED_URL,
                RETIRED_V4_CAMPAIGN_FEED_URL,
                RETIRED_V5_CAMPAIGN_FEED_URL,
            }
            else normalized_url
        )
        self.cache_path = cache_path
        self._max_response_bytes = max_response_bytes
        self._client = httpx.AsyncClient(
            timeout=timeout,
            transport=transport,
            trust_env=False,
        )

    @classmethod
    def from_settings(cls, settings: "Settings") -> "CampaignFeedClient":
        """Build the configured feed client with its cache in the state directory."""

        if settings.campaign_feed_url is None:
            raise ValueError("BITCAST_X_CAMPAIGN_FEED_URL is not configured")
        return cls(
            settings.campaign_feed_url,
            cache_path=settings.state_dir / "campaign-feed.json",
            timeout=settings.request_timeout_seconds,
            max_response_bytes=settings.campaign_feed_max_response_bytes,
        )

    async def close(self) -> None:
        """Close the underlying connection pool."""

        await self._client.aclose()

    async def fetch(self) -> CampaignFeed:
        """Return a full feed, downloading only maps absent from the local cache."""

        document = await self._fetch_document()
        maps = await asyncio.gather(*(self._resolve_map(item) for item in document.ecosystem_maps))
        self._record_map_bindings(document.ecosystem_maps)
        return CampaignFeed(
            snapshot_id=document.snapshot_id,
            published_at=document.published_at,
            campaigns=document.campaigns,
            ecosystem_maps=tuple(maps),
        )

    async def fetch_campaigns(self) -> tuple[CampaignRecord, ...]:
        """Fetch campaign metadata without downloading referenced ecosystem maps."""

        document = await self._fetch_document()
        return document.campaigns

    async def _fetch_document(self) -> CampaignManifest:
        cached = self._cached_manifest()
        headers = {"if-none-match": cached[1]} if cached is not None and cached[1] else {}
        payload, etag, not_modified = await self._get_bounded(self.url, headers=headers)
        if not_modified:
            if cached is None:
                raise ValueError("campaign endpoint returned 304 without a local cache")
            manifest = cached[0]
            self._reject_map_mutations(manifest.ecosystem_maps)
            return manifest
        manifest = CampaignManifest.model_validate_json(payload)
        self._reject_map_mutations(manifest.ecosystem_maps)
        self._write_manifest_cache(manifest, etag)
        return manifest

    async def _resolve_map(self, reference: EcosystemMapReference) -> EcosystemMap:
        cached = self._read_map_cache(reference)
        if cached is not None:
            return cached
        map_url = urljoin(self.url, reference.path)
        if urlsplit(map_url).netloc != urlsplit(self.url).netloc:
            raise ValueError("ecosystem map reference must use the campaign endpoint origin")
        payload, _etag, not_modified = await self._get_bounded(map_url)
        if not_modified:
            raise ValueError("ecosystem map returned 304 without a local cache")
        ecosystem_map = EcosystemMap.model_validate_json(payload)
        self._validate_map(reference, ecosystem_map)
        self._write_map_cache(reference, ecosystem_map)
        return ecosystem_map

    async def _get_bounded(
        self, url: str, *, headers: dict[str, str] | None = None
    ) -> tuple[bytes, str | None, bool]:
        async with self._client.stream("GET", url, headers=headers) as response:
            if response.status_code == httpx.codes.NOT_MODIFIED:
                return b"", response.headers.get("etag"), True
            response.raise_for_status()
            payload = await read_bounded(response, self._max_response_bytes, source="campaign")
            return payload, response.headers.get("etag"), False

    def _cached_manifest(self) -> tuple[CampaignManifest, str | None] | None:
        """Return this URL's cached manifest and ETag when this release can use them."""

        stored = self._read_cache()
        # ETags are only meaningful for the resource that issued them.
        if stored is None or stored.url != self.url:
            return None
        try:
            return CampaignManifest.model_validate(stored.manifest), stored.etag
        except ValueError:
            # An older manifest format is downloaded again rather than reused.
            return None

    def _read_cache(self) -> _ManifestCache | None:
        try:
            return _ManifestCache.model_validate_json(self.cache_path.read_bytes())
        except FileNotFoundError:
            return None
        except ValueError:
            # The cache is replaceable: one this release cannot read, such as a torn
            # write or a retired document shape, is a miss and is downloaded again.
            LOGGER.warning("discarding unreadable campaign manifest cache path=%s", self.cache_path)
            return None

    def _write_manifest_cache(self, manifest: CampaignManifest, etag: str | None) -> None:
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.cache_path.with_suffix(self.cache_path.suffix + ".tmp")
        payload = TypeAdapter(dict[str, Any]).dump_json(
            {"url": self.url, "etag": etag, "manifest": manifest.model_dump(mode="json")}
        )
        temporary.write_bytes(payload)
        os.replace(temporary, self.cache_path)

    @property
    def _map_cache_dir(self) -> Path:
        return self.cache_path.parent / f"{self.cache_path.name}.maps"

    @property
    def _map_bindings_path(self) -> Path:
        return self.cache_path.parent / f"{self.cache_path.name}.map-bindings.json"

    def _read_map_bindings(self) -> _EcosystemMapBindings:
        if self._map_bindings_path.exists():
            return _EcosystemMapBindings.model_validate_json(self._map_bindings_path.read_bytes())

        # Upgrade existing validators without forgetting maps they verified
        # before the binding ledger existed.  A document reference is imported
        # only when its digest-addressed payload is still present and passes the
        # normal identity, timestamp and content-digest checks.
        stored = self._read_cache()
        references: tuple[EcosystemMapReference, ...] = ()
        if stored is not None:
            try:
                # Only the references matter here, so any manifest version will do.
                references = _ManifestMapReferences.model_validate(stored.manifest).ecosystem_maps
            except ValueError:
                LOGGER.warning("cached manifest has unreadable map references; importing none")
        imported = tuple(
            _EcosystemMapBinding(
                ecosystem_id=reference.ecosystem_id,
                run_id=reference.run_id,
                digest=reference.digest,
            )
            for reference in references
            if self._read_map_cache(reference) is not None
        )
        bindings = _EcosystemMapBindings(maps=imported)
        if imported:
            self._write_map_bindings(bindings)
        return bindings

    def _write_map_bindings(self, bindings: _EcosystemMapBindings) -> None:
        self._map_bindings_path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self._map_bindings_path.with_suffix(self._map_bindings_path.suffix + ".tmp")
        temporary.write_bytes(bindings.model_dump_json().encode())
        os.replace(temporary, self._map_bindings_path)

    def _reject_map_mutations(self, references: tuple[EcosystemMapReference, ...]) -> None:
        accepted = {
            (item.ecosystem_id, item.run_id): item.digest for item in self._read_map_bindings().maps
        }
        for reference in references:
            previous = accepted.get((reference.ecosystem_id, reference.run_id))
            if previous is not None and previous != reference.digest:
                raise ProtocolError(
                    "campaign manifest changed the digest for immutable ecosystem map "
                    f"{reference.ecosystem_id}/{reference.run_id}: "
                    f"accepted {previous}, received {reference.digest}"
                )

    def _record_map_bindings(self, references: tuple[EcosystemMapReference, ...]) -> None:
        bindings = self._read_map_bindings()
        self._reject_map_mutations(references)
        known = {(item.ecosystem_id, item.run_id) for item in bindings.maps}
        additions = tuple(
            _EcosystemMapBinding(
                ecosystem_id=item.ecosystem_id,
                run_id=item.run_id,
                digest=item.digest,
            )
            for item in references
            if (item.ecosystem_id, item.run_id) not in known
        )
        if not additions:
            return
        updated = bindings.model_copy(update={"maps": bindings.maps + additions})
        self._write_map_bindings(updated)

    def _map_cache_path(self, reference: EcosystemMapReference) -> Path:
        return self._map_cache_dir / f"{reference.digest}.json"

    def _read_map_cache(self, reference: EcosystemMapReference) -> EcosystemMap | None:
        path = self._map_cache_path(reference)
        if not path.exists():
            return None
        try:
            payload = json.loads(path.read_bytes())
            if isinstance(payload, dict):
                # Releases before 3.0 cached a consumer-only max_referral_amount
                # default that was never part of a map or its digest.
                payload.pop("max_referral_amount", None)
            ecosystem_map = EcosystemMap.model_validate(payload)
            self._validate_map(reference, ecosystem_map)
        except ValueError:
            # The cache is digest-addressed, so a stale or damaged entry is just
            # a miss: the map is downloaded again and verified against its digest.
            LOGGER.warning("discarding unreadable ecosystem map cache path=%s", path)
            return None
        return ecosystem_map

    def _write_map_cache(
        self, reference: EcosystemMapReference, ecosystem_map: EcosystemMap
    ) -> None:
        self._map_cache_dir.mkdir(parents=True, exist_ok=True)
        path = self._map_cache_path(reference)
        temporary = path.with_suffix(".tmp")
        temporary.write_bytes(ecosystem_map.model_dump_json().encode())
        os.replace(temporary, path)

    @staticmethod
    def _validate_map(reference: EcosystemMapReference, ecosystem_map: EcosystemMap) -> None:
        if ecosystem_map.ecosystem_id != reference.ecosystem_id:
            raise ValueError("ecosystem map identity does not match its manifest reference")
        if ecosystem_map.updated_at != reference.updated_at:
            raise ValueError("ecosystem map timestamp does not match its manifest reference")
        if _map_digest(ecosystem_map) != reference.digest:
            raise ValueError("ecosystem map digest does not match its manifest reference")


def _map_digest(ecosystem_map: EcosystemMap) -> str:
    payload = ecosystem_map.model_dump(mode="json")
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return f"sha256-{hashlib.sha256(canonical.encode()).hexdigest()}"
