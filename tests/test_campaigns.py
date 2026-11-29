"""Tests for the public campaign snapshot client."""

import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from bitcast_x.campaign_urls import (
    CAMPAIGN_FEED_URL,
    LEGACY_CAMPAIGN_FEED_URL,
    RETIRED_V4_CAMPAIGN_FEED_URL,
    RETIRED_V5_CAMPAIGN_FEED_URL,
)
from bitcast_x.campaigns import (
    CampaignFeed,
    CampaignFeedClient,
    CampaignManifest,
    CampaignRecord,
    EcosystemMap,
    SocialAccount,
    _map_digest,
    eligible_creator_ids_for_campaign,
    eligible_creator_ids_in_map,
)
from bitcast_x.errors import ProtocolError, ResponseTooLargeError

FEED = {
    "snapshot_id": "snapshot-1",
    "published_at": "2026-08-05T12:00:00Z",
    "campaigns": [
        {
            "access": {
                "campaign_id": "campaign-1",
                "mechanism_id": 1,
                "mining_protocol": "preclaim_v2",
                "scoring_close_block": 12345,
                "exclusive_miner_hotkey": None,
            },
            "display": "Example campaign",
            "brief": "Explain the product in your own words.",
            "pools": ["example"],
            "opens_at": "2026-08-05T12:00:00Z",
            "closes_at": "2026-08-12T12:00:00Z",
            "reward_pool_usd": "1000.00",
            "required_terms": ["#example"],
        }
    ],
    "ecosystem_maps": [
        {
            "ecosystem_id": "example",
            "name": "Example",
            "eligible_creator_x_ids": ["123"],
            "updated_at": "2026-08-05T12:00:00Z",
            "accounts": [
                {
                    "x_id": "123",
                    "username": "example",
                    "influence": 1.0,
                    "followers_count": 10,
                }
            ],
        }
    ],
}


def _manifest() -> dict[str, object]:
    ecosystem_map = EcosystemMap.model_validate(FEED["ecosystem_maps"][0])  # type: ignore[index]
    digest = _map_digest(ecosystem_map)
    campaigns = deepcopy(FEED["campaigns"])
    campaigns[0]["max_members"] = 1  # type: ignore[index]
    return {
        "protocol_version": 6,
        "snapshot_id": "snapshot-1",
        "published_at": FEED["published_at"],
        "campaigns": campaigns,
        "ecosystem_maps": [
            {
                "ecosystem_id": "example",
                "run_id": 7,
                "updated_at": "2026-08-05T12:00:00Z",
                "digest": digest,
                "path": f"/api/v2/public/x/ecosystem-maps/example/7/{digest}",
                "size_bytes": 100,
            }
        ],
    }


MANIFEST_URL = "https://feed.example/api/v2/public/x/campaign-manifest"


@asynccontextmanager
async def feed_client(
    handler: Callable[[httpx.Request], Awaitable[httpx.Response]],
    cache_path: Path,
    url: str = MANIFEST_URL,
    **options: Any,
) -> AsyncIterator[CampaignFeedClient]:
    """Yield a feed client served by ``handler`` and always close it."""

    client = CampaignFeedClient(
        url, cache_path=cache_path, transport=httpx.MockTransport(handler), **options
    )
    try:
        yield client
    finally:
        await client.close()


def test_campaign_contract_accepts_legacy_null_language_as_noop() -> None:
    payload = deepcopy(FEED)
    payload["campaigns"][0]["language"] = None  # type: ignore[index]

    parsed = CampaignFeed.model_validate(payload)

    assert "language" not in parsed.campaigns[0].model_dump()


@pytest.mark.parametrize("supported", (1, 2, 5, 6))
def test_campaign_contract_accepts_supported_prompt_versions(supported: int) -> None:
    payload = deepcopy(FEED)
    payload["campaigns"][0]["prompt_version"] = supported  # type: ignore[index]

    assert CampaignFeed.model_validate(payload).campaigns[0].prompt_version == supported


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        pytest.param(
            lambda value: value["campaigns"][0].pop("max_members"),
            "must define max_members",
            id="missing-rank-cutoff",
        ),
        pytest.param(
            lambda value: value.update({"protocol_version": 2}), "protocol_version", id="v2"
        ),
        pytest.param(
            lambda value: value.update({"protocol_version": 3}), "protocol_version", id="v3"
        ),
        pytest.param(
            lambda value: value.update({"protocol_version": 4}), "protocol_version", id="v4"
        ),
        pytest.param(
            lambda value: value.update({"protocol_version": 5}), "protocol_version", id="v5"
        ),
    ],
)
def test_manifest_rejects_retired_or_incomplete_documents(mutation: object, message: str) -> None:
    payload = _manifest()
    mutation(payload)  # type: ignore[operator]

    with pytest.raises(ValidationError, match=message):
        CampaignManifest.model_validate(payload)


def test_rank_cutoff_uses_influence_then_immutable_id_for_ties() -> None:
    ecosystem = EcosystemMap(
        ecosystem_id="example",
        name="Example",
        eligible_creator_x_ids=("30", "20", "10"),
        updated_at="2026-08-05T12:00:00Z",
        accounts=(
            SocialAccount(x_id="30", username="third", influence=1.0),
            SocialAccount(x_id="20", username="second", influence=2.0),
            SocialAccount(x_id="10", username="first", influence=2.0),
        ),
    )

    assert eligible_creator_ids_in_map(ecosystem, 2) == frozenset({"10", "20"})


def test_campaign_rank_eligibility_unions_top_n_across_overlapping_maps() -> None:
    campaign = CampaignFeed.model_validate(FEED).campaigns[0].model_copy(update={"max_members": 1})
    old_map = EcosystemMap(
        ecosystem_id="example",
        name="Old map",
        eligible_creator_x_ids=("10", "20"),
        updated_at="2026-08-01T12:00:00Z",
        accounts=(
            SocialAccount(x_id="10", username="incumbent", influence=2.0),
            SocialAccount(x_id="20", username="challenger", influence=1.0),
        ),
    )
    new_map = EcosystemMap(
        ecosystem_id="example",
        name="New map",
        eligible_creator_x_ids=("10", "20"),
        updated_at="2026-08-08T12:00:00Z",
        accounts=(
            SocialAccount(x_id="20", username="challenger", influence=3.0),
            SocialAccount(x_id="10", username="incumbent", influence=1.0),
        ),
    )
    after_campaign = EcosystemMap(
        ecosystem_id="example",
        name="After campaign",
        eligible_creator_x_ids=("30",),
        updated_at=new_map.updated_at + timedelta(days=5),
        accounts=(SocialAccount(x_id="30", username="latecomer", influence=4.0),),
    )
    snapshot = CampaignFeed.model_validate(FEED).model_copy(
        update={
            "campaigns": (campaign,),
            "ecosystem_maps": (old_map, new_map, after_campaign),
        }
    )

    assert eligible_creator_ids_for_campaign(snapshot, campaign) == frozenset({"10", "20"})


def _whitelist_feed(**campaign_fields: object) -> tuple[CampaignFeed, CampaignRecord]:
    """A one-map feed ranking creator 10 above 20, with creator 30 outside the map."""

    campaign = CampaignFeed.model_validate(FEED).campaigns[0].model_copy(update=campaign_fields)
    ecosystem = EcosystemMap(
        ecosystem_id="example",
        name="Example",
        eligible_creator_x_ids=("10", "20"),
        updated_at="2026-08-01T12:00:00Z",
        accounts=(
            SocialAccount(x_id="10", username="first", influence=2.0),
            SocialAccount(x_id="20", username="second", influence=1.0),
        ),
    )
    snapshot = CampaignFeed.model_validate(FEED).model_copy(
        update={"campaigns": (campaign,), "ecosystem_maps": (ecosystem,)}
    )
    return snapshot, campaign


def test_client_whitelist_with_cutoff_requires_both_whitelist_and_rank() -> None:
    snapshot, campaign = _whitelist_feed(max_members=1, client_whitelist=("20", "10", "30"))
    assert eligible_creator_ids_for_campaign(snapshot, campaign) == frozenset({"10"})

    snapshot, campaign = _whitelist_feed(max_members=2, client_whitelist=("20", "30"))
    assert eligible_creator_ids_for_campaign(snapshot, campaign) == frozenset({"20"})


def test_client_whitelist_without_cutoff_ignores_pool_rank() -> None:
    snapshot, campaign = _whitelist_feed(max_members=None, client_whitelist=("30", "20"))

    assert eligible_creator_ids_for_campaign(snapshot, campaign) == frozenset({"20", "30"})
    assert eligible_creator_ids_for_campaign(
        snapshot, campaign, ecosystem_id="example"
    ) == frozenset({"20", "30"})


@pytest.mark.parametrize(
    ("whitelist", "message"),
    [((), "at least 1"), (("12", "12"), "unique"), (("@alice",), "numeric")],
)
def test_client_whitelist_rejects_empty_duplicate_or_handle_entries(
    whitelist: tuple[str, ...], message: str
) -> None:
    payload = deepcopy(FEED["campaigns"][0])  # type: ignore[index]
    payload["client_whitelist"] = list(whitelist)

    with pytest.raises(ValidationError, match=message):
        CampaignRecord.model_validate(payload)


def test_manifest_accepts_whitelist_only_campaigns_without_a_cutoff() -> None:
    payload = _manifest()
    campaign = payload["campaigns"][0]  # type: ignore[index]
    campaign["max_members"] = None
    campaign["client_whitelist"] = ["30"]

    parsed = CampaignManifest.model_validate(payload).campaigns[0]

    assert parsed.max_members is None
    assert parsed.client_whitelist == ("30",)
    assert parsed.model_dump(mode="json")["client_whitelist"] == ["30"]


async def test_rejects_oversized_snapshot_without_replacing_cache(tmp_path: Path) -> None:
    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"x" * 101)

    path = tmp_path / "feed.json"
    async with feed_client(
        handler, path, "https://feed.example/v2/snapshot", max_response_bytes=100
    ) as client:
        with pytest.raises(ResponseTooLargeError, match="exceeds"):
            await client.fetch()

    assert path.exists() is False


@pytest.mark.parametrize(
    "url", (LEGACY_CAMPAIGN_FEED_URL, RETIRED_V4_CAMPAIGN_FEED_URL, RETIRED_V5_CAMPAIGN_FEED_URL)
)
async def test_retired_feed_url_reads_the_v6_manifest(tmp_path: Path, url: str) -> None:
    requests: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        return httpx.Response(200, json=_manifest())

    async with feed_client(handler, tmp_path / "feed.json", url) as client:
        campaigns = await client.fetch_campaigns()

    assert client.url == CAMPAIGN_FEED_URL
    assert campaigns[0].access.campaign_id == "campaign-1"
    assert campaigns[0].max_members == 1
    # Listing campaigns reads only the manifest, never the referenced maps.
    assert requests == ["/api/v2/public/x/campaign-manifest-v6"]


async def test_split_feed_downloads_each_map_once_then_uses_digest_cache(tmp_path: Path) -> None:
    manifest = _manifest()
    calls = {"manifest": 0, "map": 0}

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("campaign-manifest"):
            calls["manifest"] += 1
            if calls["manifest"] > 1:
                return httpx.Response(304)
            return httpx.Response(200, json=manifest, headers={"etag": '"manifest-1"'})
        calls["map"] += 1
        return httpx.Response(200, json=FEED["ecosystem_maps"][0])  # type: ignore[index]

    async with feed_client(handler, tmp_path / "feed.json") as client:
        first = await client.fetch()
        second = await client.fetch()

    assert first == second
    assert calls == {"manifest": 2, "map": 1}
    assert second.campaigns[0].display == "Example campaign"
    assert second.campaigns[0].pools == ("example",)
    assert json.loads((tmp_path / "feed.json").read_text())["etag"] == '"manifest-1"'
    bindings = json.loads((tmp_path / "feed.json.map-bindings.json").read_text())
    assert bindings == {
        "version": 1,
        "maps": [
            {
                "ecosystem_id": "example",
                "run_id": 7,
                "digest": _manifest()["ecosystem_maps"][0]["digest"],  # type: ignore[index]
            }
        ],
    }


@pytest.mark.parametrize("prior_state", ("ledger", "pre-ledger-cache", "v3-era-cache"))
async def test_rejects_changed_digest_for_an_accepted_ecosystem_run(
    tmp_path: Path, prior_state: str
) -> None:
    original_manifest = _manifest()
    original_digest = original_manifest["ecosystem_maps"][0]["digest"]  # type: ignore[index]
    changed_map = deepcopy(FEED["ecosystem_maps"][0])  # type: ignore[index]
    changed_map["name"] = "Mutated after publication"
    changed_digest = _map_digest(EcosystemMap.model_validate(changed_map))
    changed_manifest = deepcopy(original_manifest)
    changed_manifest["ecosystem_maps"][0]["digest"] = changed_digest  # type: ignore[index]
    changed_manifest["ecosystem_maps"][0]["path"] = (  # type: ignore[index]
        f"/api/v2/public/x/ecosystem-maps/example/7/{changed_digest}"
    )
    manifests = [original_manifest, changed_manifest]
    map_calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal map_calls
        if request.url.path.endswith("campaign-manifest"):
            return httpx.Response(200, json=manifests.pop(0))
        map_calls += 1
        return httpx.Response(200, json=FEED["ecosystem_maps"][0])  # type: ignore[index]

    path = tmp_path / "feed.json"
    bindings_path = tmp_path / "feed.json.map-bindings.json"
    async with feed_client(handler, path) as client:
        first = await client.fetch()
        if prior_state != "ledger":
            # A cache written before the binding ledger existed: the verified
            # cached map must be imported before the new digest is judged.
            bindings_path.unlink()
        if prior_state == "v3-era-cache":
            # As releases before 3.0 left it: the retired URL and manifest format,
            # and the map cached with its retired referral default.
            path.write_text(
                json.dumps(
                    {"url": LEGACY_CAMPAIGN_FEED_URL, "etag": None, "manifest": _v3_era_manifest()}
                )
            )
            cached_map = tmp_path / "feed.json.maps" / f"{original_digest}.json"
            stale_map = {**json.loads(cached_map.read_text()), "max_referral_amount": 100.0}
            cached_map.write_text(json.dumps(stale_map))
        with pytest.raises(ProtocolError, match="changed the digest"):
            await client.fetch()

    assert first.ecosystem_maps[0].name == "Example"
    assert map_calls == 1
    cached = json.loads(path.read_text())
    assert cached["manifest"]["ecosystem_maps"][0]["digest"] == original_digest
    assert json.loads(bindings_path.read_text())["maps"] == [
        {"ecosystem_id": "example", "run_id": 7, "digest": original_digest}
    ]


async def test_accepts_and_records_a_new_ecosystem_run(tmp_path: Path) -> None:
    first_manifest = _manifest()
    next_manifest = deepcopy(first_manifest)
    next_manifest["ecosystem_maps"][0]["run_id"] = 8  # type: ignore[index]
    next_manifest["ecosystem_maps"][0]["path"] = (  # type: ignore[index]
        f"/api/v2/public/x/ecosystem-maps/example/8/"
        f"{next_manifest['ecosystem_maps'][0]['digest']}"  # type: ignore[index]
    )
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        if request.url.path.endswith("campaign-manifest"):
            calls += 1
            manifest = first_manifest if calls == 1 else next_manifest
            return httpx.Response(200, json=manifest)
        return httpx.Response(200, json=FEED["ecosystem_maps"][0])  # type: ignore[index]

    async with feed_client(handler, tmp_path / "feed.json") as client:
        await client.fetch()
        await client.fetch()

    bindings = json.loads((tmp_path / "feed.json.map-bindings.json").read_text())
    assert [(item["ecosystem_id"], item["run_id"]) for item in bindings["maps"]] == [
        ("example", 7),
        ("example", 8),
    ]


async def test_split_feed_rejects_map_whose_content_does_not_match_digest(tmp_path: Path) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("campaign-manifest"):
            return httpx.Response(200, json=_manifest())
        wrong_map = deepcopy(FEED["ecosystem_maps"][0])  # type: ignore[index]
        wrong_map["name"] = "Tampered"
        return httpx.Response(200, json=wrong_map)

    async with feed_client(handler, tmp_path / "feed.json") as client:
        with pytest.raises(ValueError, match="digest"):
            await client.fetch()

    assert (tmp_path / "feed.json.map-bindings.json").exists() is False


@pytest.mark.parametrize(
    "stale",
    [
        {"url": "https://other.example/campaign-manifest", "manifest": "replaced below"},
        {"url": MANIFEST_URL, "feed": FEED},
    ],
    ids=["different-url", "retired-v2-feed"],
)
async def test_does_not_reuse_an_etag_from_a_stale_cache(
    tmp_path: Path, stale: dict[str, object]
) -> None:
    path = tmp_path / "feed.json"
    cache = {**stale, "etag": '"snapshot-1"'}
    if "manifest" in cache:
        cache["manifest"] = _manifest()
    path.write_text(json.dumps(cache))

    async def handler(request: httpx.Request) -> httpx.Response:
        assert "if-none-match" not in request.headers
        return httpx.Response(200, json=_manifest(), headers={"etag": '"snapshot-1"'})

    async with feed_client(handler, path) as client:
        campaigns = await client.fetch_campaigns()

    assert campaigns[0].access.campaign_id == "campaign-1"
    assert json.loads(path.read_text())["url"] == str(client.url)


@pytest.mark.parametrize(
    ("cached", "downloads"),
    [
        # Releases before 3.0 cached a retired consumer-only referral default.
        (json.dumps({**FEED["ecosystem_maps"][0], "max_referral_amount": 100.0}).encode(), 0),  # type: ignore[dict-item]
        (b'{"ecosystem_id": "exam', 1),
    ],
    ids=["retired-field", "torn-write"],
)
async def test_map_cache_from_older_releases_is_reused_or_downloaded_again(
    tmp_path: Path, cached: bytes, downloads: int
) -> None:
    manifest = _manifest()
    digest = manifest["ecosystem_maps"][0]["digest"]  # type: ignore[index]
    cached_map = tmp_path / "feed.json.maps" / f"{digest}.json"
    cached_map.parent.mkdir()
    cached_map.write_bytes(cached)
    map_calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal map_calls
        if request.url.path.endswith("campaign-manifest"):
            return httpx.Response(200, json=manifest)
        map_calls += 1
        return httpx.Response(200, json=FEED["ecosystem_maps"][0])  # type: ignore[index]

    async with feed_client(handler, tmp_path / "feed.json") as client:
        feed = await client.fetch()

    assert map_calls == downloads
    assert feed.ecosystem_maps[0] == EcosystemMap.model_validate(FEED["ecosystem_maps"][0])  # type: ignore[index]


def _v3_era_manifest() -> dict[str, object]:
    """Return the manifest as releases before 3.0 cached it, in the retired v3 format."""

    manifest = _manifest()
    manifest["protocol_version"] = 3
    for campaign in manifest["campaigns"]:  # type: ignore[attr-defined]
        del campaign["max_members"]
    return manifest


@pytest.mark.parametrize(
    "cache",
    [
        b'{"url": "https://feed.example/api/v2/public/x/campaign-manifest", "etag"',
        json.dumps({"url": MANIFEST_URL, "etag": '"old"', "manifest": _v3_era_manifest()}).encode(),
    ],
    ids=["torn-write", "retired-manifest-format"],
)
async def test_unusable_manifest_cache_is_downloaded_again(tmp_path: Path, cache: bytes) -> None:
    path = tmp_path / "feed.json"
    path.write_bytes(cache)

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("campaign-manifest"):
            # Revalidating an unusable cache would leave nothing to serve on a 304.
            if "if-none-match" in request.headers:
                return httpx.Response(304)
            return httpx.Response(200, json=_manifest(), headers={"etag": '"new"'})
        return httpx.Response(200, json=FEED["ecosystem_maps"][0])  # type: ignore[index]

    async with feed_client(handler, path) as client:
        feed = await client.fetch()

    assert feed.campaigns[0].max_members == 1
    assert json.loads(path.read_text())["etag"] == '"new"'


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        pytest.param(
            lambda value: value["campaigns"].append(deepcopy(value["campaigns"][0])),
            "unique",
            id="duplicate-campaign",
        ),
        pytest.param(
            lambda value: value["campaigns"][0].update({"reward_pool_usd": "NaN"}),
            "finite and positive",
            id="non-finite-pool",
        ),
        pytest.param(
            lambda value: value["ecosystem_maps"][0].update(
                {"eligible_creator_x_ids": ["mutable-handle"]}
            ),
            "immutable numeric X IDs",
            id="mutable-creator-id",
        ),
        pytest.param(
            lambda value: value["campaigns"][0].update({"language": "en"}),
            "language filters are not supported",
            id="language-filter",
        ),
        *(
            pytest.param(
                lambda value, version=version: value["campaigns"][0].update(
                    {"prompt_version": version}
                ),
                "Input should be 1, 2, 5 or 6",
                id=f"prompt-version-{version}",
            )
            for version in (3, 4, 7)
        ),
    ],
)
def test_rejects_ambiguous_or_unsupported_consensus_feed_values(
    mutation: object, message: str
) -> None:
    payload = deepcopy(FEED)
    mutation(payload)  # type: ignore[operator]

    with pytest.raises(ValidationError, match=message):
        CampaignFeed.model_validate(payload)


async def test_campaigns_command_reads_maps_larger_than_the_protocol_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Published ecosystem maps reach several MB, well past the protocol page
    # limit (max_response_bytes); the CLI must bound them by the feed limit.
    import argparse

    from bitcast_x import main
    from bitcast_x.config import Settings

    manifest = _manifest()
    ecosystem_map = FEED["ecosystem_maps"][0]  # type: ignore[index]

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("campaign-manifest"):
            return httpx.Response(200, json=manifest)
        return httpx.Response(200, json=ecosystem_map)

    class MockedFeedClient(CampaignFeedClient):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(main, "CampaignFeedClient", MockedFeedClient)
    settings = Settings(
        state_dir=tmp_path,
        campaign_feed_url=MANIFEST_URL,
        max_response_bytes=len(json.dumps(ecosystem_map)) - 1,
    )

    feed = await main.run_command(argparse.Namespace(command="campaigns"), settings)

    assert feed is not None
    assert [c["access"]["campaign_id"] for c in feed["campaigns"]] == ["campaign-1"]


@pytest.mark.parametrize("required_link", [None, "x", "HTTPS://WWW.Example.org/Offer", "x" * 255])
def test_required_link_round_trips_without_normalizing(required_link: str | None) -> None:
    payload = {**FEED["campaigns"][0], "required_link": required_link}  # type: ignore[index]
    record = CampaignRecord.model_validate(payload)
    assert record.required_link == required_link
    for dumped in (record.model_dump(), json.loads(record.model_dump_json())):
        if required_link is None:
            assert "required_link" not in dumped
        else:
            assert dumped["required_link"] == required_link


@pytest.mark.parametrize(
    "required_link", ["", "x" * 256, " x", "x ", "a b", "a\nb", "a\tb", "a\u00a0b"]
)
def test_required_link_rejects_blank_long_or_whitespace_values(required_link: str) -> None:
    payload = {**FEED["campaigns"][0], "required_link": required_link}  # type: ignore[index]
    with pytest.raises(ValidationError, match="required_link"):
        CampaignRecord.model_validate(payload)


async def test_v4_url_cache_is_not_revalidated_at_v5(tmp_path: Path) -> None:
    manifest = _manifest()
    manifest["protocol_version"] = 4
    path = tmp_path / "feed.json"
    path.write_text(
        json.dumps({"url": RETIRED_V4_CAMPAIGN_FEED_URL, "etag": '"old"', "manifest": manifest})
    )

    async def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == CAMPAIGN_FEED_URL
        assert "if-none-match" not in request.headers
        return httpx.Response(200, json=_manifest(), headers={"etag": '"new"'})

    async with feed_client(handler, path, RETIRED_V4_CAMPAIGN_FEED_URL) as client:
        assert len(await client.fetch_campaigns()) == 1
    assert json.loads(path.read_text())["url"] == CAMPAIGN_FEED_URL
