"""Tests for independent normalized X evidence fetching."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from bitcast_x import x_provider
from bitcast_x.campaigns import EVIDENCE_GRACE_BLOCKS
from bitcast_x.x_provider import DesearchProvider, TweetFetch

Handler = Callable[[httpx.Request], Awaitable[httpx.Response]]


@asynccontextmanager
async def desearch(handler: Handler, **options: Any) -> AsyncIterator[DesearchProvider]:
    """Yield a provider whose HTTP traffic is served by ``handler``."""

    options.setdefault("searches_per_minute", 1e9)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        yield DesearchProvider("secret", client=client, **options)


async def test_desearch_maps_immutable_author_and_v2_scoring_fields() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["id"] == "123"
        assert request.headers["authorization"] == "secret"
        return httpx.Response(
            200,
            json={
                "id": "123",
                "created_at": "2026-08-05T12:00:00Z",
                "text": "Hello @Bitcast",
                "user": {"id": "456", "username": "Creator"},
                "entities": {"user_mentions": [{"screen_name": "Bitcast"}]},
                "like_count": 10,
                "retweet_count": 2,
                "reply_count": 3,
                "quote_count": 4,
                "bookmark_count": 5,
                "view_count": 100,
            },
        )

    async with desearch(handler) as provider:
        result = await provider.fetch_tweet_by_id("123")

    assert result.provider_available is True
    assert result.tweet is not None
    assert result.tweet.author_x_id == "456"
    assert result.tweet.author == "creator"
    assert result.tweet.created_at == datetime(2026, 8, 5, 12, 0, tzinfo=UTC)
    assert result.tweet.tagged_accounts == ("bitcast",)
    assert result.tweet.views_count == 100


@pytest.mark.parametrize(
    ("created_at", "expected"),
    [
        ("Thu Aug 06 18:47:13 +0000 2026", datetime(2026, 8, 6, 18, 47, 13, tzinfo=UTC)),
        ("Tue Aug 04 01:02:03 +0000 2026", datetime(2026, 8, 4, 1, 2, 3, tzinfo=UTC)),
    ],
)
async def test_desearch_parses_twitter_timestamps_starting_with_t(
    created_at: str, expected: datetime
) -> None:
    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": "123",
                "created_at": created_at,
                "text": "Hello",
                "user": {"id": "456", "username": "Creator"},
            },
        )

    async with desearch(handler) as provider:
        result = await provider.fetch_tweet_by_id("123")

    assert result.provider_available is True
    assert result.tweet is not None
    assert result.tweet.created_at == expected


async def test_missing_author_id_is_not_accepted_as_evidence() -> None:
    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": "123",
                "created_at": "2026-08-05T12:00:00Z",
                "text": "Hello",
                "user": {"username": "creator"},
            },
        )

    async with desearch(handler) as provider:
        result = await provider.fetch_tweet_by_id("123")

    assert result.provider_available is False
    assert result.tweet is None


async def test_404_is_authoritative_absence_but_429_is_unavailable() -> None:
    statuses = iter([404, 429])

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(next(statuses))

    async with desearch(handler, attempts=1) as provider:
        missing = await provider.fetch_tweet_by_id("123")
        unavailable = await provider.fetch_tweet_by_id("124")

    assert missing.provider_available is True and missing.tweet is None
    assert unavailable.provider_available is False and unavailable.tweet is None


async def test_exhausted_failure_is_cached_for_ttl_and_success_is_not_cached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = SimpleNamespace(now=1_000.0)
    monkeypatch.setattr(x_provider, "time", SimpleNamespace(monotonic=lambda: clock.now))
    statuses = [500, 500, 500]
    requests = 0

    async def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        return httpx.Response(statuses.pop(0)) if statuses else httpx.Response(200, json={})

    async with desearch(handler, attempts=3, retry_delay=0) as provider:
        first = await provider.fetch_tweet_by_id("777")  # one full retry cycle -> cached
        clock.now += x_provider._NEGATIVE_TTL_SECONDS - 1
        second = await provider.fetch_tweet_by_id("777")  # still inside the TTL
        assert requests == 3
        clock.now += 1
        third = await provider.fetch_tweet_by_id("777")  # expired -> one real fetch
        fourth = await provider.fetch_tweet_by_id("777")  # absence is not negative-cached

    assert first == second == TweetFetch(tweet=None, provider_available=False)
    assert third == fourth == TweetFetch(tweet=None, provider_available=True)
    assert requests == 5


def test_cached_failures_expire_within_the_settlement_grace_period() -> None:
    # Settlement waits EVIDENCE_GRACE_BLOCKS (12 s each) for missing evidence; a
    # failure cached for longer could never be fetched again during that wait.
    assert x_provider._NEGATIVE_TTL_SECONDS < EVIDENCE_GRACE_BLOCKS * 12


async def test_negative_cache_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(x_provider, "_NEGATIVE_CACHE_MAX", 8)

    async def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    async with desearch(handler, attempts=1) as provider:
        for index in range(12):
            await provider.fetch_tweet_by_id(str(index))

    assert list(provider._negative) == [str(index) for index in range(4, 12)]


async def test_quotes_override_retweets_and_false_quote_search_hits_are_ignored() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/retweeters"):
            return httpx.Response(
                200,
                json={"users": [{"username": "Alice"}, {"username": "Bob"}]},
            )
        return httpx.Response(
            200,
            json={
                "tweets": [
                    {
                        "id": "501",
                        "created_at": "2026-08-05T12:00:00Z",
                        "text": "A real quote",
                        "quoted_status_id": "123",
                        "user": {"id": "1", "username": "Alice"},
                    },
                    {
                        "id": "502",
                        "created_at": "2026-08-05T12:00:00Z",
                        "text": "Search false positive",
                        "quoted_status_id": "999",
                        "user": {"id": "2", "username": "Mallory"},
                    },
                ]
            },
        )

    async with desearch(handler) as provider:
        result = await provider.fetch_engagements("123")

    assert result.provider_available is True
    assert result.engagements == {"alice": "quote", "bob": "retweet"}


async def test_failed_quote_search_keeps_retweeters_but_stays_unavailable() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/retweeters"):
            return httpx.Response(200, json={"users": [{"username": "Alice"}]})
        return httpx.Response(503)

    async with desearch(handler, retry_delay=0) as provider:
        result = await provider.fetch_engagements("123")

    assert result.provider_available is False
    assert result.engagements == {"alice": "retweet"}


@pytest.mark.parametrize(("quote_count", "available"), [(0, True), (3, False)])
async def test_quote_search_is_skipped_for_a_post_nobody_quoted(
    quote_count: int, available: bool
) -> None:
    paths: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path.endswith("/retweeters"):
            return httpx.Response(200, json={"users": [{"username": "Alice"}]})
        # Desearch holds a search with no matches past the request timeout.
        raise httpx.ReadTimeout("timed out", request=request)

    async with desearch(handler, retry_delay=0) as provider:
        result = await provider.fetch_engagements("123", quote_count=quote_count)

    assert result.provider_available is available
    assert result.engagements == {"alice": "retweet"}
    assert ("/twitter" in paths) is (quote_count > 0)


async def test_identity_engagements_deduplicate_renames_and_skip_unknown_ids() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/retweeters"):
            return httpx.Response(
                200,
                json={
                    "users": [
                        {"id": "1", "username": "OldName"},
                        {"id": "1", "username": "NewName"},
                        {"id": "2", "username": "Other"},
                        {"username": "Missing"},
                        {"id": "not-an-id", "username": "Invalid"},
                    ]
                },
            )
        return httpx.Response(
            200,
            json=[
                {
                    "id": "501",
                    "created_at": "2026-08-05T12:00:00Z",
                    "text": "A real quote",
                    "quoted_status_id": "123",
                    "user": {"id": "1", "username": "Renamed"},
                }
            ],
        )

    async with desearch(handler) as provider:
        result = await provider.fetch_engagements_by_id("123")

    assert result.provider_available
    assert result.identities == (
        x_provider.EngagementIdentity(x_id="1", username="renamed", kind="quote"),
        x_provider.EngagementIdentity(x_id="2", username="other", kind="retweet"),
    )
    assert result.engagements == {
        "oldname": "retweet",
        "newname": "retweet",
        "other": "retweet",
        "missing": "retweet",
        "invalid": "retweet",
        "renamed": "quote",
    }


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """A clock the provider reads and its sleeps advance."""

    state = SimpleNamespace(now=1_000.0)

    async def sleep(seconds: float) -> None:
        state.now += seconds

    monkeypatch.setattr(x_provider, "time", SimpleNamespace(monotonic=lambda: state.now))
    monkeypatch.setattr(x_provider.asyncio, "sleep", sleep)
    return state


def _full_search(retry_after: int) -> httpx.Response:
    return httpx.Response(
        429,
        headers={"retry-after": str(retry_after)},
        json={"error_code": "x_search_at_capacity", "retry_after_seconds": retry_after},
    )


async def test_settlement_searches_are_spaced_but_post_lookups_are_not(
    clock: SimpleNamespace,
) -> None:
    started: dict[str, list[float]] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        started.setdefault(request.url.path, []).append(clock.now - 1_000)
        return httpx.Response(200, json=[])

    async with desearch(handler, searches_per_minute=3) as provider:
        for tweet_id in ("1", "2", "3"):
            await provider.fetch_tweet_by_id(tweet_id)
        assert clock.now == 1_000
        await asyncio.gather(*(provider.fetch_engagements(item) for item in ("1", "2", "3")))

    assert started["/twitter"] == [0, 20, 40]


async def test_search_refused_for_capacity_is_asked_again_after_the_given_wait(
    clock: SimpleNamespace,
) -> None:
    asked: list[float] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path != "/twitter":
            return httpx.Response(200, json={"users": []})
        asked.append(clock.now - 1_000)
        return _full_search(5) if len(asked) <= 4 else httpx.Response(200, json=[])

    async with desearch(handler, attempts=1) as provider:
        result = await provider.fetch_engagements("123")

    assert result.provider_available is True
    assert asked == pytest.approx([0, 5, 10, 15, 20])


@pytest.mark.parametrize("status", [429, 503])
async def test_failing_searches_delay_a_settlement_pass_by_minutes_at_most(
    clock: SimpleNamespace, status: int
) -> None:
    searches = 0
    healthy = False

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal searches
        if request.url.path != "/twitter":
            return httpx.Response(200, json={"users": [{"username": "Alice"}]})
        searches += 1
        if healthy:
            return httpx.Response(200, json=[])
        return _full_search(1) if status == 429 else httpx.Response(status)

    async with desearch(handler, searches_per_minute=3) as provider:
        posts = [str(item) for item in range(23)]
        results = await asyncio.gather(*(provider.fetch_engagements(item) for item in posts))
        assert not any(item.provider_available for item in results)
        assert results[0].engagements == {"alice": "retweet"}
        assert searches <= x_provider._SEARCH_FAILURES_BEFORE_PAUSE + 1
        assert clock.now - 1_000 <= 240

        healthy = True
        clock.now += x_provider._SEARCH_PAUSE_SECONDS
        assert (await provider.fetch_engagements("1")).provider_available


async def test_search_waiting_its_turn_is_not_sent_once_an_earlier_one_is_refused() -> None:
    searches = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal searches
        if request.url.path != "/twitter":
            return httpx.Response(200, json={"users": []})
        searches += 1
        # The refusal arrives while the second search waits for its turn.
        await asyncio.sleep(0.02)
        return _full_search(300)

    async with desearch(handler, searches_per_minute=600) as provider:
        results = await asyncio.gather(*(provider.fetch_engagements(item) for item in ("1", "2")))

    assert searches == 1
    assert not any(item.provider_available for item in results)


async def test_long_refusal_never_holds_settlement_and_stops_searches_until_it_passes(
    clock: SimpleNamespace,
) -> None:
    searches = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal searches
        if request.url.path != "/twitter":
            return httpx.Response(200, json={"users": []})
        searches += 1
        return _full_search(3600) if searches == 1 else httpx.Response(200, json=[])

    async with desearch(handler) as provider:
        first = await provider.fetch_engagements("1")
        second = await provider.fetch_engagements("2")
        assert (searches, clock.now) == (1, 1_000)
        clock.now += 3600
        third = await provider.fetch_engagements("3")

    assert not first.provider_available and not second.provider_available
    assert third.provider_available and searches == 2


@pytest.mark.parametrize("x_id", ["", "alice", "-1", "1.2"])
def test_engagement_identity_requires_decimal_id(x_id: str) -> None:
    with pytest.raises(ValueError):
        x_provider.EngagementIdentity(x_id=x_id, username="alice", kind="retweet")
