"""Generic application-control service layered over the reusable miner SDK."""

import asyncio
import hashlib
import json
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

from bitcast_x.campaigns import CampaignRecord
from bitcast_x.errors import ProtocolError
from bitcast_x.miner.engine import MinerSdk
from bitcast_x.miner.errors import ErrorCode, OperationError
from bitcast_x.miner.results import MinerResultsClient
from bitcast_x.miner.store import EventStatus, OperationMetadata
from bitcast_x.protocol import MAX_ACTIVE_CLAIMS

GRACE_SUBMISSION_COMMIT_TIMEOUT_SECONDS = 30.0


class CampaignSource(Protocol):
    """Fallback campaign operation required by offline development miners."""

    async def fetch_campaigns(self) -> tuple[CampaignRecord, ...]: ...

    async def close(self) -> None: ...


def _fingerprint(payload: dict[str, object]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(canonical).hexdigest()


def _timestamp(nanoseconds: int) -> str:
    return (
        datetime.fromtimestamp(nanoseconds / 1_000_000_000, tz=UTC)
        .isoformat()
        .replace("+00:00", "Z")
    )


@dataclass(slots=True)
class MinerControlService:
    """Join local durable operations with authorized central read data."""

    sdk: MinerSdk
    campaign_source: CampaignSource
    commit_timeout_seconds: float
    results_client: MinerResultsClient | None = None
    enabled_ecosystem_ids: tuple[str, ...] = ()
    # Qualification is derived from stake, which changes rarely. Caching it
    # briefly removes live chain RPCs from every submission/claim without
    # meaningfully delaying the moment a newly-qualified miner can act.
    qualification_ttl_seconds: float = 60.0
    _qualification_cache: tuple[float, dict[str, Any]] | None = field(
        default=None, repr=False, init=False
    )

    async def _require_qualified(self) -> None:
        """Fail before accepting creator operations an unqualified miner cannot earn from."""

        status = await self.qualification_status_cached()
        if not status.get("eligible", False):
            reason = status.get("reason", "unknown")
            raise OperationError(ErrorCode.MINER_NOT_QUALIFIED, f"miner is not qualified: {reason}")

    async def qualification_status_cached(self) -> dict[str, Any]:
        """Qualification snapshot, cached for a bounded window.

        A negative (not-eligible) result is only trusted within the same
        window; a fresh cache also keeps any UI-facing qualification endpoint
        at most ``qualification_ttl_seconds`` behind the chain.
        """

        if (
            self._qualification_cache is not None
            and time.monotonic() - self._qualification_cache[0] < self.qualification_ttl_seconds
        ):
            return self._qualification_cache[1]
        status = await self.sdk.qualification_status()
        self._qualification_cache = (time.monotonic(), status)
        return status

    def _ecosystems(self, requested: tuple[str, ...] = ()) -> tuple[str, ...]:
        configured = set(self.enabled_ecosystem_ids)
        if requested and configured and not set(requested).issubset(configured):
            raise OperationError(
                ErrorCode.ECOSYSTEM_NOT_ENABLED, "requested ecosystem is not enabled by this miner"
            )
        return requested or self.enabled_ecosystem_ids

    async def ecosystems(self) -> list[dict[str, Any]]:
        if self.results_client is None:
            return [
                {
                    "ecosystem_id": ecosystem_id,
                    "name": ecosystem_id.replace("_", " ").title(),
                    "status": "active",
                    "enabled": True,
                }
                for ecosystem_id in self.enabled_ecosystem_ids
            ]
        items = await self.results_client.ecosystems()
        enabled = set(self.enabled_ecosystem_ids)
        return [
            {**item, "enabled": True}
            for item in items
            if not enabled or item.get("ecosystem_id") in enabled
        ]

    async def campaigns(
        self,
        ecosystem_ids: tuple[str, ...] = (),
    ) -> list[dict[str, Any]]:
        selected = self._ecosystems(ecosystem_ids)
        if self.results_client is not None:
            return list(await self.results_client.campaigns(selected))
        campaigns = await self.campaign_source.fetch_campaigns()
        return [
            campaign.model_dump(mode="json")
            for campaign in campaigns
            if (not selected or bool(set(campaign.pools).intersection(selected)))
            and (
                campaign.access.exclusive_miner_hotkey is None
                or campaign.access.exclusive_miner_hotkey == self.sdk.engine.miner_hotkey
            )
        ]

    async def leaderboard(
        self,
        ecosystem_ids: tuple[str, ...] = (),
        *,
        limit: int = 100,
        offset: int = 0,
    ) -> dict[str, Any]:
        if self.results_client is None:
            raise ProtocolError("central leaderboard service is unavailable")
        selected = self._ecosystems(ecosystem_ids)
        result = dict(
            await self.results_client.leaderboard(
                selected,
                limit=limit,
                offset=offset,
            )
        )
        allowed = set(selected)
        if not allowed:
            return result

        accounts: list[dict[str, Any]] = []
        for account in result.get("accounts", []):
            scores = {
                ecosystem_id: score
                for ecosystem_id, score in account.get("scores", {}).items()
                if ecosystem_id in allowed
            }
            if not scores:
                continue
            accounts.append(
                {
                    **account,
                    "score": max(scores.values()),
                    "scores": scores,
                }
            )
        result["ecosystem_ids"] = list(selected)
        result["accounts"] = accounts
        return result

    async def campaign(self, campaign_id: str) -> dict[str, Any] | None:
        if self.results_client is not None:
            try:
                campaign = await self.results_client.campaign(campaign_id)
            except Exception as error:
                if getattr(getattr(error, "response", None), "status_code", None) == 404:
                    return None
                raise
            pools = set(campaign.get("ecosystem_ids", []))
            if self.enabled_ecosystem_ids and not pools.intersection(self.enabled_ecosystem_ids):
                return None
            return campaign
        return next(
            (
                campaign
                for campaign in await self.campaigns()
                if (
                    campaign.get("campaign_id") == campaign_id
                    or campaign.get("access", {}).get("campaign_id") == campaign_id
                )
            ),
            None,
        )

    async def _available_campaign(self, campaign_id: str) -> dict[str, Any]:
        """Return a campaign this miner may operate on, or refuse the operation."""

        campaign = await self.campaign(campaign_id)
        if campaign is None:
            raise OperationError(
                ErrorCode.CAMPAIGN_NOT_FOUND, "campaign is not available to this miner"
            )
        return campaign

    async def eligibility(self, campaign_id: str, creator_x_id: str) -> dict[str, Any]:
        await self._available_campaign(campaign_id)
        return await self._creator_eligibility(campaign_id, creator_x_id)

    async def _creator_eligibility(self, campaign_id: str, creator_x_id: str) -> dict[str, Any]:
        """Fetch evidence after this operation has checked campaign visibility."""
        if self.results_client is None:
            raise ProtocolError("central eligibility service is unavailable")
        result = dict(await self.results_client.eligibility(campaign_id, creator_x_id))
        enabled = set(self.enabled_ecosystem_ids)
        if not enabled:
            return result

        evidence = [
            item
            for item in result.get("eligible_ecosystems", [])
            if item.get("ecosystem_id") in enabled
        ]
        badges = [item for item in result.get("badges", []) if item.get("ecosystem_id") in enabled]
        eligible_in_enabled_ecosystem = any(item.get("eligible", False) for item in evidence)
        result["eligible_ecosystems"] = evidence
        result["badges"] = badges
        result["eligible"] = bool(result.get("eligible")) and eligible_in_enabled_ecosystem
        result["claim_eligible"] = (
            bool(result.get("claim_eligible")) and eligible_in_enabled_ecosystem
        )
        result["eligible_if_published_now"] = (
            bool(result.get("eligible_if_published_now")) and eligible_in_enabled_ecosystem
        )
        if not eligible_in_enabled_ecosystem and result.get("reason") == "eligible":
            result["reason"] = "creator_not_eligible"
        return result

    async def campaign_tweets(
        self,
        campaign_id: str,
        ecosystem_ids: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        await self._available_campaign(campaign_id)
        if self.results_client is None:
            raise ProtocolError("central campaign results service is unavailable")
        return await self.results_client.campaign_tweets(
            campaign_id,
            self._ecosystems(ecosystem_ids),
        )

    async def create_claim(
        self,
        campaign_id: str,
        creator_x_id: str,
        draft: str,
        *,
        idempotency_key: str,
        external_id: str | None = None,
    ) -> dict[str, Any]:
        """Validate, persist, and commit a pre-publication claim."""

        await self._require_qualified()
        campaign = await self._available_campaign(campaign_id)
        if not campaign.get("capabilities", {}).get("can_claim", False):
            raise ProtocolError("campaign does not accept claims")
        eligibility = await self._creator_eligibility(campaign_id, creator_x_id)
        if not eligibility.get("claim_eligible", False):
            raise OperationError(
                ErrorCode.CREATOR_NOT_ELIGIBLE, "creator is not eligible to claim this campaign"
            )
        metadata = OperationMetadata(
            idempotency_key=idempotency_key,
            request_fingerprint=_fingerprint(
                {
                    "campaign_id": campaign_id,
                    "creator_x_id": creator_x_id,
                    "draft": draft,
                    "external_id": external_id,
                }
            ),
            campaign_snapshot_id=str(campaign["campaign_snapshot_id"]),
            ecosystem_ids=tuple(campaign.get("ecosystem_ids", [])),
            creator_x_id=creator_x_id,
            external_id=external_id,
        )
        claim_id = self.sdk.create_claim(
            campaign_id=campaign_id,
            creator_x_id=creator_x_id,
            draft=draft,
            metadata=metadata,
        )
        await self._await_commit()
        claim = self.claim_status(claim_id)
        if claim is None:
            raise ProtocolError("durable claim disappeared")
        return claim

    async def submit_tweet(
        self,
        campaign_id: str,
        tweet_id: str,
        claim_id: str | None,
        creator_x_id: str,
        *,
        idempotency_key: str,
        external_id: str | None = None,
    ) -> dict[str, Any]:
        """Validate and durably accept a published tweet mapping."""

        await self._require_qualified()
        campaign = await self._available_campaign(campaign_id)
        if not campaign.get("capabilities", {}).get("can_submit", False):
            raise ProtocolError("campaign does not accept submissions")
        requires_claim = bool(campaign.get("capabilities", {}).get("requires_claim", True))
        if requires_claim and claim_id is None:
            raise ProtocolError("campaign requires a safe pre-publication claim")
        if not requires_claim and claim_id is not None:
            raise ProtocolError("direct campaign submissions must not include a claim")
        grace_submission = not requires_claim and campaign.get("status") == "evaluating"
        scoring_close_block: int | None = None
        if grace_submission:
            candidate = campaign.get("scoring_close_block")
            if isinstance(candidate, bool) or not isinstance(candidate, int) or candidate < 0:
                raise ProtocolError("campaign scoring close block is invalid")
            scoring_close_block = candidate
        operation_snapshot_id = str(campaign["campaign_snapshot_id"])
        operation_ecosystem_ids = tuple(campaign.get("ecosystem_ids", []))
        if claim_id is not None:
            claim = self.claim_status(claim_id)
            if claim is None:
                raise OperationError(
                    ErrorCode.CLAIM_NOT_FOUND, "submission claim_id does not belong to this miner"
                )
            if claim.get("campaign_id") != campaign_id:
                raise ProtocolError("claim campaign does not match submission campaign")
            if claim.get("creator_x_id") != creator_x_id:
                raise ProtocolError("claim creator does not match submission creator")
            if not claim.get("usability", {}).get("safe_to_post", False):
                await self._require_correctable_claim(claim_id)
            operation_snapshot_id = str(claim["campaign_snapshot_id"])
            operation_ecosystem_ids = tuple(claim.get("ecosystem_ids", []))
        else:
            eligibility = await self._creator_eligibility(campaign_id, creator_x_id)
            # Direct campaigns submit an existing tweet rather than authorize a
            # new publication. The central can_submit capability bounds both
            # the posting window and its evaluation-day submission grace;
            # validators separately enforce that the tweet was published by
            # campaign.closes_at.
            if not eligibility.get("eligible", False):
                raise OperationError(
                    ErrorCode.CREATOR_NOT_ELIGIBLE,
                    "creator is not eligible to submit to this campaign",
                )

        metadata = OperationMetadata(
            idempotency_key=idempotency_key,
            request_fingerprint=_fingerprint(
                {
                    "campaign_id": campaign_id,
                    "tweet_id": tweet_id,
                    "claim_id": claim_id,
                    "creator_x_id": creator_x_id,
                    "external_id": external_id,
                }
            ),
            campaign_snapshot_id=operation_snapshot_id,
            ecosystem_ids=operation_ecosystem_ids,
            creator_x_id=creator_x_id,
            external_id=external_id,
        )
        submission_id = self.sdk.submit_tweet(
            campaign_id=campaign_id,
            tweet_id=tweet_id,
            claim_id=claim_id,
            creator_x_id=creator_x_id,
            metadata=metadata,
        )
        if grace_submission:
            commitment_block = await self._await_submission_commit(submission_id)
            if scoring_close_block is None or commitment_block > scoring_close_block:
                raise OperationError(
                    ErrorCode.SUBMISSION_DEADLINE_PASSED,
                    "submission deadline passed before on-chain commitment",
                )
        submission = await self.submission_status(submission_id)
        if submission is None:
            raise ProtocolError("durable submission disappeared")
        return submission

    async def _require_correctable_claim(self, claim_id: str) -> None:
        """Refuse a consumed claim unless validators rejected the attribution of all its tweets.

        Validators consume a claim only by accepting a tweet's attribution, so a creator who
        submitted the wrong post can correct it. A tweet rejected only by the brief check kept
        its attribution, which consumed the claim. The claim is never reopened for new drafts.
        """

        store = self.sdk.engine.store
        rejected = store.rejected_claim_submissions(claim_id)
        if rejected and self.results_client is not None:
            results = await asyncio.gather(
                *(self.results_client.submission(submission_id) for submission_id in rejected)
            )
            # Re-read after awaiting: the caller queues without yielding, so a correction
            # queued meanwhile by a concurrent request is seen here.
            if (
                all(
                    (result.get("attribution") or {}).get("status") == "rejected"
                    for result in results
                )
                and store.rejected_claim_submissions(claim_id) == rejected
            ):
                return
        raise OperationError(ErrorCode.CLAIM_NOT_SAFE_TO_POST, "claim is not safe to post")

    @staticmethod
    def _claim_resource(receipt: dict[str, object]) -> dict[str, Any]:
        status = str(receipt["status"])
        usability = {
            EventStatus.WAITING_FOR_COMMITMENT.value: "pending",
            EventStatus.SAFE_TO_POST.value: "active",
            EventStatus.EVICTED.value: "evicted",
            EventStatus.CONSUMED.value: "consumed",
        }.get(status, "expired")
        return {
            "claim_id": receipt["claim_id"],
            "external_id": receipt["external_id"],
            "campaign_id": receipt["campaign_id"],
            "campaign_snapshot_id": receipt["campaign_snapshot_id"],
            "ecosystem_ids": receipt["ecosystem_ids"],
            "creator_x_id": receipt["creator_x_id"],
            "commitment": receipt["commitment"],
            "usability": {
                "status": usability,
                "safe_to_post": status == EventStatus.SAFE_TO_POST.value,
                "maximum_active_claims": MAX_ACTIVE_CLAIMS,
                "evicted_by_claim_id": receipt["evicted_by_claim_id"],
                "consumed_by_submission_id": receipt["consumed_by_submission_id"],
            },
            "created_at": _timestamp(int(str(receipt["created_ns"]))),
            "updated_at": _timestamp(int(str(receipt["updated_ns"]))),
        }

    def claim_status(self, claim_id: str) -> dict[str, Any] | None:
        receipt = self.sdk.engine.store.receipt(claim_id)
        if receipt is None or receipt["kind"] != "claim":
            return None
        return self._claim_resource(receipt)

    def claims(
        self,
        *,
        campaign_id: str | None = None,
        creator_x_id: str | None = None,
        external_id: str | None = None,
        ecosystem_ids: tuple[str, ...] = (),
    ) -> list[dict[str, Any]]:
        receipts = self.sdk.engine.store.receipts(
            kind="claim",
            campaign_id=campaign_id,
            creator_x_id=creator_x_id,
            external_id=external_id,
            ecosystem_ids=self._ecosystems(ecosystem_ids),
        )
        return [self._claim_resource(receipt) for receipt in receipts]

    def _submission_resources(self, receipts: list[dict[str, object]]) -> list[dict[str, Any]]:
        """Project submission receipts, reading every referenced claim in one query."""

        store = self.sdk.engine.store
        claim_ids = {str(receipt["claim_id"]) for receipt in receipts if receipt["claim_id"]}
        claims = store.receipts(kind="claim", event_ids=tuple(claim_ids)) if claim_ids else []
        commitments = {str(claim["event_id"]): claim["commitment"] for claim in claims}
        return [self._submission_resource(receipt, commitments) for receipt in receipts]

    @staticmethod
    def _submission_resource(
        receipt: dict[str, object],
        claim_commitments: dict[str, object],
    ) -> dict[str, Any]:
        claim_id = receipt["claim_id"]
        return {
            "submission_id": receipt["submission_id"],
            "external_id": receipt["external_id"],
            "campaign_id": receipt["campaign_id"],
            "campaign_snapshot_id": receipt["campaign_snapshot_id"],
            "ecosystem_ids": receipt["ecosystem_ids"],
            "tweet_id": receipt["tweet_id"],
            "claim_id": claim_id,
            "creator": {"submitted_x_id": receipt["creator_x_id"]},
            "status": receipt["status"],
            "claim_commitment": (
                None if claim_id is None else claim_commitments.get(str(claim_id))
            ),
            "submission_commitment": receipt["commitment"],
            "created_at": _timestamp(int(str(receipt["created_ns"]))),
            "updated_at": _timestamp(int(str(receipt["updated_ns"]))),
        }

    async def submission_status(self, submission_id: str) -> dict[str, Any] | None:
        receipt = self.sdk.engine.store.receipt(submission_id)
        if receipt is None or receipt["kind"] != "submission":
            return None
        local = self._submission_resources([receipt])[0]
        if self.results_client is None:
            return local
        result = await self.results_client.submission(submission_id)
        return self._merge_submission(local, result)

    @staticmethod
    def _merge_submission(local: dict[str, Any], central: dict[str, Any]) -> dict[str, Any]:
        central_values = {key: value for key, value in central.items() if value is not None}
        merged = {**local, **central_values}
        if (
            local.get("status") == EventStatus.TWEET_RECEIVED.value
            and central.get("status") == EventStatus.VERIFICATION_PENDING.value
        ):
            merged["status"] = local["status"]
        local_creator = local.get("creator") or {}
        central_creator = central.get("creator") or {}
        merged["creator"] = {**local_creator, **central_creator}
        merged["submission_commitment"] = local["submission_commitment"]
        merged["created_at"] = local["created_at"]
        return merged

    async def submissions(
        self,
        *,
        campaign_id: str | None = None,
        creator_x_id: str | None = None,
        tweet_id: str | None = None,
        external_id: str | None = None,
        ecosystem_ids: tuple[str, ...] = (),
    ) -> list[dict[str, Any]]:
        receipts = self.sdk.engine.store.receipts(
            kind="submission",
            campaign_id=campaign_id,
            creator_x_id=creator_x_id,
            external_id=external_id,
            ecosystem_ids=self._ecosystems(ecosystem_ids),
        )
        if tweet_id is not None:
            receipts = [receipt for receipt in receipts if receipt["tweet_id"] == tweet_id]
        local = self._submission_resources(receipts)
        if self.results_client is None:
            return local
        central = await self.results_client.submissions(
            campaign_id=campaign_id,
            tweet_id=tweet_id,
        )
        by_id = {str(item["submission_id"]): item for item in central}
        return [
            self._merge_submission(item, by_id[str(item["submission_id"])])
            if str(item["submission_id"]) in by_id
            else item
            for item in local
        ]

    async def sync_submission_results(self) -> None:
        """Persist final central results for locally pending submissions."""

        if self.results_client is None:
            return
        pending = self.sdk.engine.store.submission_ids(EventStatus.VERIFICATION_PENDING)
        if not pending:
            return
        central = await self.results_client.submissions()
        by_id = {str(item["submission_id"]): item for item in central}
        for submission_id in pending:
            result = by_id.get(submission_id)
            if result is None:
                continue
            status = result.get("status")
            if status == EventStatus.ATTRIBUTED.value:
                self.sdk.record_submission_result(submission_id, EventStatus.ATTRIBUTED)
            elif status == EventStatus.REJECTED.value:
                self.sdk.record_submission_result(submission_id, EventStatus.REJECTED)

    async def qualification(self) -> dict[str, object]:
        """Read the on-chain miner qualification snapshot (cached briefly)."""

        return dict(await self.qualification_status_cached())

    async def _await_commit(self) -> None:
        """Wait briefly for finalization while durable work survives timeout."""

        try:
            await asyncio.wait_for(
                self.sdk.engine.commit_ready(force=True),
                timeout=self.commit_timeout_seconds,
            )
        except TimeoutError:
            return

    async def _await_submission_commit(self, submission_id: str) -> int:
        """Force batches until one grace-period submission has a finalized position."""

        async def commit_until_finalized() -> int:
            while True:
                receipt = self.sdk.engine.store.receipt(submission_id)
                if receipt is None or receipt["kind"] != "submission":
                    raise ProtocolError("durable submission disappeared")
                commitment = receipt.get("commitment")
                if isinstance(commitment, dict) and commitment.get("status") == "finalized":
                    block = commitment.get("block")
                    if isinstance(block, bool) or not isinstance(block, int) or block < 0:
                        raise ProtocolError("finalized submission block is invalid")
                    return block
                committed = await self.sdk.engine.commit_ready(force=True)
                if committed is None:
                    raise ProtocolError("submission is not queued for commitment")

        timeout = min(self.commit_timeout_seconds, GRACE_SUBMISSION_COMMIT_TIMEOUT_SECONDS)
        try:
            return await asyncio.wait_for(commit_until_finalized(), timeout=timeout)
        except TimeoutError as error:
            raise OperationError(
                ErrorCode.SUBMISSION_COMMITMENT_PENDING,
                "submission commitment was not confirmed before request timeout",
                retryable=True,
            ) from error
