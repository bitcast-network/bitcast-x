"""Campaign contracts remain pinned across feed changes and protocol retirement."""

import json
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import ValidationError

from bitcast_x.campaign_urls import (
    CAMPAIGN_FEED_URL,
    RETIRED_V4_CAMPAIGN_FEED_URL,
    RETIRED_V5_CAMPAIGN_FEED_URL,
)
from bitcast_x.campaigns import CampaignFeed, CampaignFeedClient, CampaignRecord, _map_digest
from bitcast_x.chain import ChainCommitment
from bitcast_x.protocol import (
    AttributionReason,
    CampaignAccess,
    ClaimEvent,
    CommitmentEnvelope,
    CommittedBatch,
    DraftReveal,
    MiningProtocol,
    SubmissionEvent,
)
from bitcast_x.rewards import TweetReward
from bitcast_x.validator.preview import PreviewStore
from bitcast_x.validator.reconciliation import CampaignReconciler
from bitcast_x.validator.store import ValidatorStore
from bitcast_x.x_provider import Tweet, TweetFetch

NOW = datetime(2026, 8, 5, tzinfo=UTC)
HOTKEY = "5E2FKe891uQ7Y1xQ1PLjU7WAouhkxbdJhmovEapJ2cUQv5oA"
MUTABLE_CAMPAIGN_FIELDS = (
    "mechanism_id",
    "scoring_close_block",
    "exclusive_miner_hotkey",
    "display",
    "brief",
    "pools",
    "opens_at",
    "closes_at",
    "reward_pool_usd",
    "required_terms",
    "tag",
    "quoted_tweet_id",
    "required_link",
    "client_whitelist",
    "inclusion_keywords",
    "prompt_version",
    "max_tweets_per_creator",
    "cap",
    "emission_start_block",
    "emission_end_block",
)


def campaign(campaign_id: str) -> CampaignRecord:
    return CampaignRecord(
        access=CampaignAccess(
            campaign_id=campaign_id,
            mechanism_id=1,
            mining_protocol=MiningProtocol.PRECLAIM_V2,
            scoring_close_block=20,
        ),
        display=campaign_id,
        brief="brief",
        pools=("eco",),
        opens_at=NOW,
        closes_at=NOW + timedelta(days=1),
        reward_pool_usd="700",
        emission_start_block=30,
        emission_end_block=40,
    )


def mutate_campaign_contract(record: CampaignRecord, field: str) -> CampaignRecord:
    """Return one valid campaign whose named consensus field differs."""

    if field in {"mechanism_id", "scoring_close_block", "exclusive_miner_hotkey"}:
        access_updates: dict[str, object] = {
            "mechanism_id": 2,
            "scoring_close_block": 21,
            "exclusive_miner_hotkey": HOTKEY,
        }
        return record.model_copy(
            update={"access": record.access.model_copy(update={field: access_updates[field]})}
        )
    updates: dict[str, object] = {
        "display": "changed display",
        "brief": "changed brief",
        "pools": ("other",),
        "opens_at": NOW - timedelta(hours=1),
        "closes_at": NOW + timedelta(days=2),
        "reward_pool_usd": "701",
        "required_terms": ("#required",),
        "tag": "#tag",
        "quoted_tweet_id": "123",
        "required_link": "example.org/product",
        "client_whitelist": ("123",),
        "inclusion_keywords": ("keyword",),
        "prompt_version": 2,
        "max_tweets_per_creator": 2,
        "cap": 0.5,
        "emission_start_block": 31,
        "emission_end_block": 41,
    }
    return record.model_copy(update={field: updates[field]})


def feed(*campaigns: CampaignRecord) -> CampaignFeed:
    return CampaignFeed(
        snapshot_id="snapshot",
        published_at=NOW,
        campaigns=campaigns,
        ecosystem_maps=(),
    )


def freeze_positive_campaign(store: ValidatorStore, record: CampaignRecord) -> None:
    """Persist the smallest positive economic outcome that makes a contract final."""

    campaign_id = record.access.campaign_id
    campaign_json = record.model_dump_json()
    store.persist_reconciliation(
        snapshot_id="frozen",
        campaign_id=campaign_id,
        campaign_json=campaign_json,
        results=[],
    )
    store.persist_campaign_rewards(
        snapshot_id="frozen",
        campaign_id=campaign_id,
        campaign_json=campaign_json,
        rewards=[
            TweetReward(
                campaign_id=campaign_id,
                tweet_id="1",
                creator_x_id="creator",
                miner_hotkey=HOTKEY,
                score=1.0,
                daily_usd_floor=1.0,
            )
        ],
        decisions=[],
    )


def test_zero_value_v3_campaign_reopens_after_contract_edit(tmp_path) -> None:
    """Reproduce the quarantined campaign's empty V3 state and recover it in place."""

    store = ValidatorStore(tmp_path / "validator.sqlite3")
    original = campaign("083_bittensor")
    changed = original.model_copy(update={"tag": "@@Bitcast_network"})
    store.bind_campaign_protocols((original,))
    store.persist_reconciliation(
        snapshot_id="old-snapshot",
        campaign_id=original.access.campaign_id,
        campaign_json=original.model_dump_json(),
        results=[],
    )
    store.persist_scores(original.access.campaign_id, [])
    store.persist_campaign_rewards(
        snapshot_id="old-snapshot",
        campaign_id=original.access.campaign_id,
        campaign_json=original.model_dump_json(),
        rewards=[],
        decisions=[],
    )
    store.record_publication(
        "old-snapshot",
        original.access.campaign_id,
        run_id="v3:old-snapshot:083_bittensor",
        payload={"brief_id": original.access.campaign_id, "tweets": []},
        succeeded=True,
    )

    assert store.campaign_finalized(original.access.campaign_id) is False
    assert store.publication_succeeded(original.access.campaign_id) is False
    assert store.bind_campaign_protocols((changed,)) == (changed,)

    store.persist_reconciliation(
        snapshot_id="new-snapshot",
        campaign_id=changed.access.campaign_id,
        campaign_json=changed.model_dump_json(),
        results=[],
    )

    assert (
        store.reconciliation(
            "new-snapshot",
            changed.access.campaign_id,
            changed.model_dump_json(),
        )
        == []
    )
    assert store.scored_reconciliation(changed.access.campaign_id) is None
    assert store.campaign_rewards(changed.access.campaign_id, changed.model_dump_json()) is None


@pytest.mark.parametrize("field", MUTABLE_CAMPAIGN_FIELDS)
def test_complete_campaign_contract_adopts_latest_feed_before_results_freeze(
    tmp_path, field: str
) -> None:
    store = ValidatorStore(tmp_path / "validator.sqlite3")
    original = campaign("same")
    changed = mutate_campaign_contract(original, field)

    assert store.bind_campaign_protocols((original,)) == (original,)
    assert store.bind_campaign_protocols((changed,)) == (changed,)
    assert ValidatorStore(store.path).bind_campaign_protocols((changed,)) == (changed,)


@pytest.mark.parametrize("field", MUTABLE_CAMPAIGN_FIELDS)
def test_complete_campaign_contract_uses_frozen_version_after_results_freeze(
    tmp_path, caplog: pytest.LogCaptureFixture, field: str
) -> None:
    store = ValidatorStore(tmp_path / "validator.sqlite3")
    original = campaign("same")
    unrelated = campaign("unrelated")
    store.bind_campaign_protocols((original, unrelated))
    freeze_positive_campaign(store, original)

    with caplog.at_level("ERROR"):
        bound = store.bind_campaign_protocols(
            (mutate_campaign_contract(original, field), unrelated)
        )

    assert bound == (original, unrelated)
    assert "using frozen contract campaign=same" in caplog.text


@pytest.mark.parametrize(
    "bound_cutoff", [None, 150], ids=["cutoff-added-after-binding", "cutoff-absent-at-freeze"]
)
def test_frozen_results_replay_when_only_one_contract_has_a_rank_cutoff(
    tmp_path, bound_cutoff: int | None
) -> None:
    # Before max_members existed, a campaign could be bound from a record without it and
    # frozen from one with it (or the reverse); its frozen results must keep replaying.
    store = ValidatorStore(tmp_path / "validator.sqlite3")
    bound = campaign("same").model_copy(update={"max_members": bound_cutoff})
    frozen = bound.model_copy(update={"max_members": 150 if bound_cutoff is None else None})
    store.bind_campaign_protocols((bound,))
    freeze_positive_campaign(store, frozen)

    (replayed,) = store.bind_campaign_protocols((frozen,))

    contract = replayed.model_dump_json()
    assert store.reconciliation("next", "same", contract) == []
    assert store.campaign_rewards("same", contract) is not None


def test_whitelist_only_contract_does_not_match_a_ranked_contract_after_freeze(
    tmp_path, caplog: pytest.LogCaptureFixture
) -> None:
    # Without a whitelist a missing cutoff is a legacy placeholder; with one it means
    # whitelist-only eligibility, so adding a cutoff after rewards freeze is a mutation.
    store = ValidatorStore(tmp_path / "validator.sqlite3")
    frozen = campaign("same").model_copy(update={"client_whitelist": ("456",)})
    store.bind_campaign_protocols((frozen,))
    freeze_positive_campaign(store, frozen)

    with caplog.at_level("ERROR"):
        bound = store.bind_campaign_protocols((frozen.model_copy(update={"max_members": 150}),))

    assert bound == (frozen,)
    assert "using frozen contract campaign=same" in caplog.text


def test_featured_pin_does_not_freeze_campaign_contract(tmp_path) -> None:
    """A pinned featured tweet never blocks a campaign edit before settlement.

    Covers the 112_ares incident: the brand raised max_members after the
    featured tweet was pinned, and every cycle rejected the edit.
    """

    original = campaign("same").model_copy(update={"max_members": 350})
    changed = original.model_copy(update={"max_members": 750})
    store = ValidatorStore(tmp_path / "validator.sqlite3")
    store.bind_campaign_protocols((original,))
    store.pin_featured_tweet_selection(
        campaign_id="same",
        campaign_json=original.model_dump_json(),
        tweet_id="1",
        selection_pool=("1", "2"),
        selected_block=5,
        selected_at=NOW,
    )

    assert store.bind_campaign_protocols((changed,)) == (changed,)
    selection = store.featured_tweet_selection("same")
    assert selection is not None and selection.tweet_id == "1"
    # The pin records the adopted contract so older releases accept it on rollback.
    with sqlite3.connect(tmp_path / "validator.sqlite3") as connection:
        pin_contract = connection.execute(
            "SELECT campaign_json FROM featured_tweet_selections WHERE campaign_id = 'same'"
        ).fetchone()[0]
    assert pin_contract == changed.model_dump_json()

    # Settled economics freeze whichever contract was in force at settlement.
    freeze_positive_campaign(store, changed)
    assert store.bind_campaign_protocols((changed.model_copy(update={"max_members": 1000}),)) == (
        changed,
    )


def retired_contract_json(record: CampaignRecord) -> str:
    """Return a contract as stored by releases that still ran legacy campaigns."""

    return record.model_dump_json().replace('"preclaim_v2"', '"legacy_connection"')


def test_retired_campaign_mode_is_rejected_by_the_feed_model() -> None:
    payload = feed(campaign("retired")).model_dump(mode="json")
    payload["campaigns"][0]["access"]["mining_protocol"] = "legacy_connection"

    with pytest.raises(ValidationError, match="mining_protocol"):
        CampaignFeed.model_validate(payload)


@pytest.mark.parametrize(
    "stored_contract",
    (
        pytest.param(lambda _record: "unreadable", id="unreadable"),
        pytest.param(retired_contract_json, id="retired-mode"),
    ),
)
def test_unreadable_frozen_contract_is_quarantined_not_fatal(
    tmp_path, caplog: pytest.LogCaptureFixture, stored_contract: Callable[[CampaignRecord], str]
) -> None:
    store = ValidatorStore(tmp_path / "validator.sqlite3")
    frozen = campaign("frozen")
    unaffected = campaign("unaffected")
    store.bind_campaign_protocols((frozen, unaffected))
    freeze_positive_campaign(store, frozen)
    with sqlite3.connect(tmp_path / "validator.sqlite3") as connection:
        connection.execute(
            "UPDATE campaign_protocols SET campaign_contract_json = ? WHERE campaign_id = ?",
            (stored_contract(frozen), "frozen"),
        )
        connection.execute(
            "UPDATE reconciliations SET campaign_json = ? WHERE campaign_id = ?",
            (stored_contract(frozen), "frozen"),
        )
    current = campaign("new")

    with caplog.at_level("CRITICAL"):
        bound = store.bind_campaign_protocols((frozen, unaffected, current))
        reconciled = store.reconciled_campaigns()

    assert bound == (unaffected, current)
    assert reconciled == []
    assert "quarantined campaign with unreadable frozen contract campaign=frozen" in caplog.text


def test_archived_legacy_binding_does_not_block_current_campaigns(tmp_path) -> None:
    store = ValidatorStore(tmp_path / "validator.sqlite3")
    retired = campaign("retired")
    with sqlite3.connect(tmp_path / "validator.sqlite3") as connection:
        connection.execute(
            """
            INSERT INTO campaign_protocols(
                campaign_id, mining_protocol, exclusive_miner_hotkey, campaign_contract_json
            ) VALUES ('retired', 'legacy_connection', NULL, ?)
            """,
            (retired_contract_json(retired),),
        )
    current = campaign("new")

    assert store.bind_campaign_protocols((current,)) == (current,)
    with sqlite3.connect(tmp_path / "validator.sqlite3") as connection:
        assert connection.execute(
            "SELECT mining_protocol FROM campaign_protocols WHERE campaign_id = ?",
            ("retired",),
        ).fetchone() == ("legacy_connection",)


# Literal contract shape emitted by release 4b3960f, not constructed by today's serializer.
OLD_CAMPAIGN_JSON = (
    '{"access":{"campaign_id":"same","mechanism_id":1,"mining_protocol":"preclaim_v2",'
    '"scoring_close_block":20,"exclusive_miner_hotkey":null},"display":"same","brief":"brief",'
    '"pools":["eco"],"opens_at":"2026-08-05T00:00:00Z","closes_at":"2026-08-06T00:00:00Z",'
    '"reward_pool_usd":"700","required_terms":[],"tag":null,"quoted_tweet_id":null,'
    '"inclusion_keywords":[],"prompt_version":1,"max_tweets_per_creator":null,'
    '"max_members":150,"cap":null,"emission_start_block":30,"emission_end_block":40}'
)


@pytest.mark.parametrize("explicit_null", [False, True])
def test_old_contract_serialization_and_binding_are_unchanged(
    tmp_path: Path, explicit_null: bool
) -> None:
    payload = json.loads(OLD_CAMPAIGN_JSON)
    if explicit_null:
        payload["required_link"] = None
        payload["client_whitelist"] = None
    record = CampaignRecord.model_validate(payload)
    assert record.model_dump_json() == OLD_CAMPAIGN_JSON
    assert record.model_dump(mode="json") == json.loads(OLD_CAMPAIGN_JSON)
    for field in ("required_link", "client_whitelist"):
        assert field not in record.model_dump()
        assert field not in feed(record).model_dump()["campaigns"][0]
    store = ValidatorStore(tmp_path / "validator.sqlite3")
    with sqlite3.connect(store.path) as connection:
        connection.execute(
            "INSERT INTO campaign_protocols "
            "(campaign_id, mining_protocol, exclusive_miner_hotkey, campaign_contract_json) "
            "VALUES ('same', 'preclaim_v2', NULL, ?)",
            (OLD_CAMPAIGN_JSON,),
        )
    assert store.bind_campaign_protocols((record,)) == (record,)
    with sqlite3.connect(store.path) as connection:
        assert connection.execute(
            "SELECT campaign_contract_json FROM campaign_protocols WHERE campaign_id = 'same'"
        ).fetchone() == (OLD_CAMPAIGN_JSON,)


@pytest.mark.parametrize("has_link", [False, True])
async def test_required_link_upgrade_preserves_old_state_and_enforces_new_campaign(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, has_link: bool
) -> None:
    """Restart from v4 contracts, frozen economics, preview entries and manifest cache."""
    from bitcast_x.campaigns import EcosystemMap, SocialAccount

    path = tmp_path / "validator.sqlite3"
    store = ValidatorStore(path)
    old = CampaignRecord.model_validate_json(OLD_CAMPAIGN_JSON)
    store.bind_campaign_protocols((old,))
    freeze_positive_campaign(store, old)
    # Persist the literal release bytes in every contract-bearing table.
    with sqlite3.connect(path) as connection:
        for statement in (
            "UPDATE campaign_protocols SET campaign_contract_json = ? WHERE campaign_id = 'same'",
            "UPDATE reconciliations SET campaign_json = ? WHERE campaign_id = 'same'",
            "UPDATE campaign_rewards SET campaign_json = ? WHERE campaign_id = 'same'",
        ):
            connection.execute(statement, (OLD_CAMPAIGN_JSON,))
        old_queries = (
            "SELECT * FROM campaign_protocols WHERE campaign_id = 'same'",
            "SELECT * FROM reconciliations WHERE campaign_id = 'same'",
            "SELECT * FROM campaign_rewards WHERE campaign_id = 'same'",
        )
        old_rows = {query: connection.execute(query).fetchall() for query in old_queries}
        schema = connection.execute(
            "SELECT name, sql FROM sqlite_master WHERE type = 'table' ORDER BY name"
        ).fetchall()

    preview_path = tmp_path / "preview.sqlite3"
    PreviewStore(preview_path).close()
    # Old normalized tweet JSON has no links field; do not use the new Tweet serializer.
    preview_json = (
        '{"result":{"tweet":{"tweet_id":"999","author_x_id":"456",'
        '"created_at":"2026-08-05T00:10:00Z","text":"A useful product",'
        '"author":"creator"},"provider_available":true},'
        '"refreshed_at":"2026-08-05T00:20:00Z","attempted_at":"2026-08-05T00:20:00Z",'
        '"last_attempt_available":true}'
    )
    engagement_json = (
        '{"result":{"engagements":{"reader":"retweet"},"provider_available":true},'
        '"refreshed_at":"2026-08-05T00:20:00Z","attempted_at":"2026-08-05T00:20:00Z",'
        '"last_attempt_available":true}'
    )
    publication_json = (
        '{"payload_hash":"old-hash","run_id":"old-preview","payload":{"tweets":[]},'
        '"attempted_at":"2026-08-05T00:20:00Z","succeeded":true}'
    )
    preview_rows = [
        ("engagements:999", engagement_json, 1),
        ("publication:same", publication_json, 1),
        ("tweet:999", preview_json, 1),
    ]
    with sqlite3.connect(preview_path) as connection:
        connection.executemany("INSERT INTO preview_entries VALUES (?, ?, ?)", preview_rows)
    preview = PreviewStore(preview_path)
    try:
        evidence = preview.preview_tweet_evidence("999")
        assert evidence is not None and evidence.result.tweet is not None
        engagements = preview.preview_engagement_evidence("999")
        assert engagements is not None
        assert engagements.result.engagements == {"reader": "retweet"}
        publication = preview.preview_publication("same")
        assert publication is not None and publication.succeeded
        assert publication.run_id == "old-preview"
    finally:
        preview.close()

    linked_payload = {
        **json.loads(OLD_CAMPAIGN_JSON),
        "access": {**old.access.model_dump(mode="json"), "campaign_id": "linked"},
        "required_link": "HTTPS://WWW.Example.org/Product",
    }
    ecosystem = EcosystemMap(
        ecosystem_id="eco",
        name="Eco",
        eligible_creator_x_ids=("456",),
        updated_at=NOW,
        accounts=(SocialAccount(x_id="456", username="creator", influence=1.0),),
    )
    digest = _map_digest(ecosystem)
    manifest = {
        "protocol_version": 6,
        "snapshot_id": "upgrade",
        "published_at": NOW.isoformat(),
        "campaigns": [json.loads(OLD_CAMPAIGN_JSON), linked_payload],
        "ecosystem_maps": [
            {
                "ecosystem_id": "eco",
                "run_id": 1,
                "updated_at": NOW.isoformat(),
                "digest": digest,
                "path": f"/api/v2/public/x/ecosystem-maps/{digest}",
                "size_bytes": 100,
            }
        ],
    }
    cache = tmp_path / "campaign-feed.json"
    cache.write_text(
        json.dumps(
            {
                "url": RETIRED_V4_CAMPAIGN_FEED_URL,
                "etag": '"v4"',
                "manifest": {
                    **manifest,
                    "protocol_version": 4,
                    "campaigns": [json.loads(OLD_CAMPAIGN_JSON)],
                },
            }
        )
    )

    async def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == CAMPAIGN_FEED_URL:
            assert "if-none-match" not in request.headers
            return httpx.Response(200, json=manifest)
        assert request.url.path == f"/api/v2/public/x/ecosystem-maps/{digest}"
        return httpx.Response(200, json=ecosystem.model_dump(mode="json"))

    client = CampaignFeedClient(
        RETIRED_V4_CAMPAIGN_FEED_URL, cache_path=cache, transport=httpx.MockTransport(handler)
    )
    try:
        snapshot = await client.fetch()
    finally:
        await client.close()
    store = ValidatorStore(path)
    assert store.bind_campaign_protocols(snapshot.campaigns) == snapshot.campaigns
    assert store.reconciliation("upgrade", "same", old.model_dump_json()) == []
    frozen_rewards = store.campaign_rewards("same", old.model_dump_json())
    assert frozen_rewards is not None and frozen_rewards[0][0].daily_usd_floor == 1.0
    assert store.reconciled_campaigns() == [old]

    text = "A useful product with a thoughtful recovery experience."
    reveal = DraftReveal(claim_id="01" * 16, draft=text, nonce="02" * 32)
    claim = ClaimEvent(
        claim_id=reveal.claim_id,
        campaign_id="linked",
        creator_x_id="456",
        created_at=NOW + timedelta(minutes=1),
        draft_commitment=reveal.commitment(),
    )
    first = CommittedBatch.create(
        miner_hotkey=HOTKEY, sequence=1, previous_batch_hash=None, events=(claim,)
    )
    submission = SubmissionEvent(
        submission_id="03" * 16,
        campaign_id="linked",
        tweet_id="999",
        claim_id=claim.claim_id,
        miner_hotkey=HOTKEY,
        creator_x_id="456",
    )
    second = CommittedBatch.create(
        miner_hotkey=HOTKEY,
        sequence=2,
        previous_batch_hash=first.batch_hash,
        events=(submission,),
        reveals=(reveal,),
    )
    for block, batch, minute in ((10, first, 1), (11, second, 20)):
        store.persist_verified(
            batch,
            ChainCommitment(
                hotkey=HOTKEY,
                block=block,
                extrinsic_index=0,
                timestamp=NOW + timedelta(minutes=minute),
                envelope=CommitmentEnvelope(
                    sequence=batch.sequence,
                    event_count=len(batch.events),
                    batch_hash=bytes.fromhex(batch.batch_hash),
                ),
            ),
        )
    published = Tweet(
        tweet_id="999",
        author_x_id="456",
        author="creator",
        # A link X left unshortened counts without any lookup.
        text=f"{text} https://example.org/product" if has_link else text,
        created_at=NOW + timedelta(minutes=10),
    )
    provider = AsyncMock()
    provider.fetch_tweet_by_id.return_value = TweetFetch(tweet=published, provider_available=True)
    qualification = AsyncMock()
    qualification.eligible.return_value = True
    results = await CampaignReconciler(store, provider, qualification).reconcile_feed(
        snapshot, finalized_block=30
    )
    linked_results = [item for item in results if item.campaign_id == "linked"]
    assert len(linked_results) == 1
    assert linked_results[0].accepted is has_link
    if not has_link:
        assert linked_results[0].reason is AttributionReason.REQUIRED_LINK_MISSING
    assert "quarantin" not in caplog.text.lower()
    assert "using frozen contract" not in caplog.text
    with sqlite3.connect(path) as connection:
        for query, rows in old_rows.items():
            assert connection.execute(query).fetchall() == rows
        assert (
            connection.execute(
                "SELECT name, sql FROM sqlite_master WHERE type = 'table' ORDER BY name"
            ).fetchall()
            == schema
        )
    with sqlite3.connect(preview_path) as connection:
        assert (
            connection.execute(
                "SELECT key, value_json, updated_ns FROM preview_entries ORDER BY key"
            ).fetchall()
            == preview_rows
        )


async def test_client_whitelist_upgrade_preserves_old_state_and_accepts_only_invitees(
    tmp_path: Path,
) -> None:
    """Restart from a cached v5 manifest; v6 whitelist campaigns gate creators as published."""
    from bitcast_x.campaigns import EcosystemMap, SocialAccount

    path = tmp_path / "validator.sqlite3"
    store = ValidatorStore(path)
    old = CampaignRecord.model_validate_json(OLD_CAMPAIGN_JSON)
    store.bind_campaign_protocols((old,))
    freeze_positive_campaign(store, old)
    old_row_query = "SELECT * FROM campaign_protocols WHERE campaign_id = 'same'"
    with sqlite3.connect(path) as connection:
        old_row = connection.execute(old_row_query).fetchall()

    def whitelisted(campaign_id: str, **fields: object) -> dict[str, object]:
        payload = json.loads(OLD_CAMPAIGN_JSON)
        payload["access"]["campaign_id"] = campaign_id
        return {**payload, **fields}

    # Creator 456 outranks 457; 458 is in no map at all.
    ecosystem = EcosystemMap(
        ecosystem_id="eco",
        name="Eco",
        eligible_creator_x_ids=("456", "457"),
        updated_at=NOW,
        accounts=(
            SocialAccount(x_id="456", username="first", influence=2.0),
            SocialAccount(x_id="457", username="second", influence=1.0),
        ),
    )
    digest = _map_digest(ecosystem)
    reference = {
        "ecosystem_id": "eco",
        "run_id": 1,
        "updated_at": NOW.isoformat(),
        "digest": digest,
        "path": f"/api/v2/public/x/ecosystem-maps/{digest}",
        "size_bytes": 100,
    }
    manifest = {
        "protocol_version": 6,
        "snapshot_id": "whitelist",
        "published_at": NOW.isoformat(),
        "campaigns": [
            json.loads(OLD_CAMPAIGN_JSON),
            whitelisted("invited", max_members=None, client_whitelist=["457", "458"]),
            whitelisted("narrowed", max_members=1, client_whitelist=["456", "457"]),
        ],
        "ecosystem_maps": [reference],
    }
    cache = tmp_path / "campaign-feed.json"
    cache.write_text(
        json.dumps(
            {
                "url": RETIRED_V5_CAMPAIGN_FEED_URL,
                "etag": '"v5"',
                "manifest": {
                    **manifest,
                    "protocol_version": 5,
                    "campaigns": [json.loads(OLD_CAMPAIGN_JSON)],
                },
            }
        )
    )

    async def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == CAMPAIGN_FEED_URL:
            assert "if-none-match" not in request.headers
            return httpx.Response(200, json=manifest)
        assert request.url.path == f"/api/v2/public/x/ecosystem-maps/{digest}"
        return httpx.Response(200, json=ecosystem.model_dump(mode="json"))

    client = CampaignFeedClient(
        RETIRED_V5_CAMPAIGN_FEED_URL, cache_path=cache, transport=httpx.MockTransport(handler)
    )
    try:
        snapshot = await client.fetch()
    finally:
        await client.close()
    store = ValidatorStore(path)
    assert store.bind_campaign_protocols(snapshot.campaigns) == snapshot.campaigns

    text = "A useful product with a thoughtful recovery experience."
    entries = (
        ("invited", "458", "901"),
        ("invited", "456", "902"),
        ("narrowed", "456", "903"),
        ("narrowed", "457", "904"),
    )
    reveals = [
        DraftReveal(claim_id=f"{index:032x}", draft=text, nonce="02" * 32)
        for index, _entry in enumerate(entries, start=1)
    ]
    claims = tuple(
        ClaimEvent(
            claim_id=reveal.claim_id,
            campaign_id=campaign_id,
            creator_x_id=creator,
            created_at=NOW + timedelta(minutes=1),
            draft_commitment=reveal.commitment(),
        )
        for reveal, (campaign_id, creator, _tweet) in zip(reveals, entries, strict=True)
    )
    submissions = tuple(
        SubmissionEvent(
            submission_id=f"{index:032x}",
            campaign_id=claim.campaign_id,
            tweet_id=tweet_id,
            claim_id=claim.claim_id,
            miner_hotkey=HOTKEY,
            creator_x_id=claim.creator_x_id,
        )
        for index, (claim, (_campaign, _creator, tweet_id)) in enumerate(
            zip(claims, entries, strict=True), start=100
        )
    )
    first = CommittedBatch.create(
        miner_hotkey=HOTKEY, sequence=1, previous_batch_hash=None, events=claims
    )
    second = CommittedBatch.create(
        miner_hotkey=HOTKEY,
        sequence=2,
        previous_batch_hash=first.batch_hash,
        events=submissions,
        reveals=tuple(reveals),
    )
    for block, batch, minute in ((10, first, 1), (11, second, 20)):
        store.persist_verified(
            batch,
            ChainCommitment(
                hotkey=HOTKEY,
                block=block,
                extrinsic_index=0,
                timestamp=NOW + timedelta(minutes=minute),
                envelope=CommitmentEnvelope(
                    sequence=batch.sequence,
                    event_count=len(batch.events),
                    batch_hash=bytes.fromhex(batch.batch_hash),
                ),
            ),
        )
    tweets = {
        tweet_id: Tweet(
            tweet_id=tweet_id,
            author_x_id=creator,
            author=f"creator{creator}",
            text=text,
            created_at=NOW + timedelta(minutes=10),
        )
        for _campaign, creator, tweet_id in entries
    }

    async def fetch_tweet(tweet_id: str) -> TweetFetch:
        return TweetFetch(tweet=tweets[tweet_id], provider_available=True)

    provider = AsyncMock()
    provider.fetch_tweet_by_id.side_effect = fetch_tweet
    qualification = AsyncMock()
    qualification.eligible.return_value = True
    results = await CampaignReconciler(store, provider, qualification).reconcile_feed(
        snapshot, finalized_block=30
    )

    outcomes = {
        (item.campaign_id, item.tweet_id): (item.accepted, item.reason)
        for item in results
        if item.campaign_id != "same"
    }
    not_eligible = AttributionReason.CREATOR_NOT_ELIGIBLE_FOR_CAMPAIGN
    assert outcomes == {
        ("invited", "901"): (True, AttributionReason.ACCEPTED),
        ("invited", "902"): (False, not_eligible),
        ("narrowed", "903"): (True, AttributionReason.ACCEPTED),
        ("narrowed", "904"): (False, not_eligible),
    }
    with sqlite3.connect(path) as connection:
        assert connection.execute(old_row_query).fetchall() == old_row
