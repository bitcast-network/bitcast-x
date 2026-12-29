"""Normalized X data boundary and async Desearch implementation."""

import asyncio
import time
from datetime import UTC, datetime
from typing import Any, Literal, Protocol

import httpx
from pydantic import BaseModel, ConfigDict, Field, field_validator

_RETRYABLE = {408, 429, 500, 502, 503, 504}

# Desearch currently answers a retryable 5xx status for tweets that no longer
# exist on X. Remember exhausted failures for a TTL so dead IDs cost one probe
# per TTL window instead of full retry storms on every encounter. The TTL is well
# inside settlement's evidence grace period, so settlement asks again while it waits.
_NEGATIVE_TTL_SECONDS = 3600
_NEGATIVE_CACHE_MAX = 4096

# Desearch serves X search from capacity all its customers share. A search beyond it
# is refused with a free 429 whose Retry-After gives the wait, usually seconds, and is
# asked again after it, so a busy minute does not leave settlement without evidence.
_SEARCH_PATH = "/twitter"
# Settlement runs before weights are set, so searches must not hold it up for long. No
# search waits longer than this for Desearch, and after this many failures in a row all
# searches pause; until then they report unavailable without asking.
_SEARCH_MAX_WAIT_SECONDS = 60.0
_SEARCH_FAILURES_BEFORE_PAUSE = 8
_SEARCH_PAUSE_SECONDS = 300.0


class Tweet(BaseModel):
    """Stable normalized tweet evidence consumed by reconciliation and scoring."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tweet_id: str = Field(pattern=r"^[0-9]+$")
    author_x_id: str = Field(pattern=r"^[0-9]+$")
    created_at: datetime
    text: str
    author: str
    tagged_accounts: tuple[str, ...] = ()
    retweeted_user: str | None = None
    retweeted_tweet_id: str | None = None
    quoted_user: str | None = None
    quoted_tweet_id: str | None = None
    lang: str = "und"
    favorite_count: int = Field(default=0, ge=0)
    retweet_count: int = Field(default=0, ge=0)
    reply_count: int = Field(default=0, ge=0)
    quote_count: int = Field(default=0, ge=0)
    bookmark_count: int = Field(default=0, ge=0)
    views_count: int = Field(default=0, ge=0)
    in_reply_to_status_id: str | None = None
    in_reply_to_user: str | None = None

    @field_validator("created_at")
    @classmethod
    def normalize_created_at(cls, value: datetime) -> datetime:
        """Require an aware provider timestamp and normalize it to UTC."""

        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("tweet created_at must be timezone-aware")
        return value.astimezone(UTC)


class TweetFetch(BaseModel):
    """Distinguish authoritative absence from an unavailable provider."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tweet: Tweet | None
    provider_available: bool


class EngagementIdentity(BaseModel):
    """One immutable engager identity; usernames are display evidence only."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    x_id: str = Field(pattern=r"^[0-9]+$")
    username: str
    kind: Literal["retweet", "quote"]


class EngagementFetch(BaseModel):
    """Normalized max-one-contribution engagement map for v2 scoring.

    When ``provider_available`` is false the map holds only what could be fetched.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    engagements: dict[str, str]
    provider_available: bool
    identities: tuple[EngagementIdentity, ...] = ()


class XProvider(Protocol):
    """Fetch operations only; validation never depends on provider wire shapes."""

    async def fetch_tweet_by_id(self, tweet_id: str) -> TweetFetch: ...

    async def fetch_engagements(
        self, tweet_id: str, *, quote_count: int | None = None
    ) -> EngagementFetch: ...

    async def fetch_engagements_by_id(
        self, tweet_id: str, *, quote_count: int | None = None
    ) -> EngagementFetch: ...

    async def close(self) -> None: ...


class DesearchProvider:
    """Fetch exact posts from Desearch and normalize them onto immutable evidence."""

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str = "https://api.desearch.ai",
        timeout: float = 30.0,
        attempts: int = 3,
        retry_delay: float = 1.0,
        searches_per_minute: float = 3.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        if not api_key.strip():
            raise ValueError("Desearch API key cannot be empty")
        if attempts <= 0 or retry_delay < 0 or searches_per_minute <= 0:
            raise ValueError("Desearch retry settings are invalid")
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout
        self._attempts = attempts
        self._retry_delay = retry_delay
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(trust_env=False)
        self._headers = {"Authorization": api_key.strip()}
        # tweet_id -> monotonic expiry of the negative verdict.
        self._negative: dict[str, float] = {}
        self._search_interval = 60.0 / searches_per_minute
        self._search_turn = asyncio.Lock()
        self._next_search = 0.0
        self._search_not_before = 0.0
        self._search_failures = 0

    def _prune_negative(self, now: float) -> None:
        """Drop expired negative verdicts and keep the cache bounded."""

        cache = self._negative
        for tweet_id in [key for key, expiry in cache.items() if expiry <= now]:
            del cache[tweet_id]
        while len(cache) > _NEGATIVE_CACHE_MAX:
            cache.pop(next(iter(cache)))

    async def close(self) -> None:
        """Close an internally owned HTTP pool."""

        if self._owns_client:
            await self._client.aclose()

    async def fetch_tweet_by_id(self, tweet_id: str) -> TweetFetch:
        """Fetch one exact post, retrying only transport and transient server failures."""

        unavailable = TweetFetch(tweet=None, provider_available=False)
        now = time.monotonic()
        self._prune_negative(now)
        if tweet_id in self._negative:
            return unavailable
        response = await self._get("/twitter/post", {"id": tweet_id})
        if response is None:
            return unavailable
        if response.status_code in _RETRYABLE:
            self._negative[tweet_id] = now + _NEGATIVE_TTL_SECONDS
            self._prune_negative(now)
            return unavailable
        if response.status_code == 404:
            return TweetFetch(tweet=None, provider_available=True)
        try:
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError):
            return unavailable
        if isinstance(payload, list):
            payload = payload[0] if payload else None
        if not isinstance(payload, dict) or not payload:
            return TweetFetch(tweet=None, provider_available=True)
        tweet = _parse_desearch_tweet(payload)
        return TweetFetch(tweet=tweet, provider_available=tweet is not None)

    async def fetch_engagements(
        self, tweet_id: str, *, quote_count: int | None = None
    ) -> EngagementFetch:
        """Fetch retweeters and quotes concurrently; quotes override retweets as in v2.

        ``quote_count`` is the post's own quote count when the caller has it. Zero
        skips the quote search, which can only come back empty.
        """

        lookups = [self._request_json("/twitter/post/retweeters", {"id": tweet_id})]
        # Since 2026-10-09 Desearch holds a search with no matches for about 30
        # seconds before answering, longer than the request timeout, so searching
        # for quotes of an unquoted post made its engagement unavailable.
        if quote_count != 0:
            lookups.append(
                self._request_json(
                    _SEARCH_PATH,
                    {"query": f"quoted_tweet_id:{tweet_id}", "sort": "Latest", "count": 100},
                )
            )
        results = await asyncio.gather(*lookups)
        retweeters, retweeters_available = results[0]
        quotes, quotes_available = results[1] if len(results) > 1 else ([], True)
        engagements: dict[str, str] = {}
        identities: dict[str, EngagementIdentity] = {}
        users = retweeters.get("users", []) if isinstance(retweeters, dict) else []
        for user in users:
            if not isinstance(user, dict):
                continue
            username = str(user.get("username") or user.get("screen_name") or "").lower()
            if username:
                engagements[username] = "retweet"
            x_id = _optional_numeric(user.get("id"))
            if x_id is not None and x_id.isascii():
                identities[x_id] = EngagementIdentity(x_id=x_id, username=username, kind="retweet")
        quote_items = (
            quotes
            if isinstance(quotes, list)
            else (quotes.get("tweets", []) if isinstance(quotes, dict) else [])
        )
        for payload in quote_items:
            if not isinstance(payload, dict):
                continue
            parsed = _parse_desearch_tweet(payload)
            if parsed is not None and parsed.quoted_tweet_id == tweet_id:
                engagements[parsed.author] = "quote"
                identities[parsed.author_x_id] = EngagementIdentity(
                    x_id=parsed.author_x_id, username=parsed.author, kind="quote"
                )
        # A failed lookup leaves the result unavailable, so settlement still waits
        # for complete evidence, but it keeps whatever the other lookup returned.
        return EngagementFetch(
            engagements=engagements,
            provider_available=retweeters_available and quotes_available,
            identities=tuple(identities.values()),
        )

    async def fetch_engagements_by_id(
        self, tweet_id: str, *, quote_count: int | None = None
    ) -> EngagementFetch:
        """Fetch immutable IDs without resolving missing identities from handles."""

        return await self.fetch_engagements(tweet_id, quote_count=quote_count)

    async def _request_json(
        self, path: str, params: dict[str, Any]
    ) -> tuple[dict[str, Any] | list[Any] | None, bool]:
        response = await self._get(path, params)
        if response is None or response.status_code in _RETRYABLE:
            return None, False
        try:
            response.raise_for_status()
            payload = response.json()
        except (httpx.HTTPError, ValueError):
            return None, False
        return payload if isinstance(payload, (dict, list)) else None, True

    async def _get(self, path: str, params: dict[str, Any]) -> httpx.Response | None:
        """GET with backoff on transport errors and transient statuses.

        Returns the first non-retryable response, the final retryable one, or
        None when the final attempt failed in transport. Searches wait for their
        turn, and one refused with a Retry-After is asked again after that wait
        without using an attempt; None also means that searches are paused.
        """

        search = path == _SEARCH_PATH
        attempt = 0
        while attempt < self._attempts:
            if search and not await self._take_search_turn():
                return None
            final = attempt + 1 == self._attempts
            try:
                response = await self._client.get(
                    f"{self._base_url}{path}",
                    params=params,
                    headers=self._headers,
                    timeout=self._timeout,
                )
            except httpx.HTTPError:
                if search:
                    self._record_search(failed=True)
                if final:
                    return None
            else:
                if search:
                    retry_after = _retry_after(response)
                    self._record_search(
                        failed=response.status_code in _RETRYABLE, retry_after=retry_after or 0.0
                    )
                    if retry_after is not None:
                        continue
                if final or response.status_code not in _RETRYABLE:
                    return response
            await asyncio.sleep(self._retry_delay * (2**attempt))
            attempt += 1
        return None

    async def _take_search_turn(self) -> bool:
        """Wait until the next search may start; False while searches are paused."""

        async with self._search_turn:
            # A search already sent can hold the next one back while this one waits, so
            # look again after every wait.
            while True:
                now = time.monotonic()
                if self._search_not_before - now > _SEARCH_MAX_WAIT_SECONDS:
                    return False
                start = max(self._next_search, self._search_not_before)
                if start <= now:
                    self._next_search = now + self._search_interval
                    return True
                await asyncio.sleep(start - now)

    def _record_search(self, *, failed: bool, retry_after: float = 0.0) -> None:
        """Hold the next search for ``retry_after``, or for a pause after a run of failures."""

        self._search_failures = self._search_failures + 1 if failed else 0
        if self._search_failures >= _SEARCH_FAILURES_BEFORE_PAUSE:
            self._search_failures = 0
            retry_after = max(retry_after, _SEARCH_PAUSE_SECONDS)
        self._search_not_before = max(self._search_not_before, time.monotonic() + retry_after)


def _retry_after(response: httpx.Response) -> float | None:
    """Seconds a 429 asks to wait, or None for any other response or a missing value."""

    value = response.headers.get("retry-after", "")
    return float(value) if response.status_code == 429 and value.isdecimal() else None


def _parse_desearch_tweet(payload: dict[str, Any]) -> Tweet | None:
    """Map the proven v2 Desearch shape while requiring immutable author identity."""

    user = payload.get("user") or {}
    if not isinstance(user, dict):
        return None
    tweet_id = str(payload.get("id") or "")
    text = str(payload.get("text") or "")
    author_x_id = str(user.get("id") or user.get("rest_id") or "")
    author = str(user.get("username") or user.get("screen_name") or "").lower()
    created_at = _parse_timestamp(payload.get("created_at"))
    if (
        not tweet_id.isdigit()
        or not author_x_id.isdigit()
        or not text
        or not author
        or created_at is None
    ):
        return None
    retweet = payload.get("retweet") or {}
    quote = payload.get("quote") or {}
    entities = payload.get("entities") or {}
    mentions = entities.get("user_mentions") or [] if isinstance(entities, dict) else []
    return Tweet(
        tweet_id=tweet_id,
        author_x_id=author_x_id,
        created_at=created_at,
        text=text,
        author=author,
        tagged_accounts=tuple(
            str(mention.get("screen_name")).lower()
            for mention in mentions
            if isinstance(mention, dict) and mention.get("screen_name")
        ),
        retweeted_user=_nested_username(retweet),
        retweeted_tweet_id=_optional_numeric(retweet.get("id")) if retweet else None,
        quoted_user=_nested_username(quote),
        quoted_tweet_id=_optional_numeric(payload.get("quoted_status_id")),
        lang=str(payload.get("lang") or "und"),
        favorite_count=int(payload.get("like_count") or 0),
        retweet_count=int(payload.get("retweet_count") or 0),
        reply_count=int(payload.get("reply_count") or 0),
        quote_count=int(payload.get("quote_count") or 0),
        bookmark_count=int(payload.get("bookmark_count") or 0),
        views_count=int(payload.get("view_count") or payload.get("views_count") or 0),
        in_reply_to_status_id=_optional_numeric(payload.get("in_reply_to_status_id")),
        in_reply_to_user=(str(payload.get("in_reply_to_screen_name") or "").lower() or None),
    )


def _parse_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        if value.endswith("Z") or (
            len(value) > 10 and value[4] == "-" and value[7] == "-" and value[10] == "T"
        ):
            return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)
        return datetime.strptime(value, "%a %b %d %H:%M:%S %z %Y").astimezone(UTC)
    except ValueError:
        return None


def _nested_username(value: Any) -> str | None:
    if not isinstance(value, dict) or not isinstance(value.get("user"), dict):
        return None
    user = value["user"]
    return str(user.get("username") or user.get("screen_name") or "").lower() or None


def _optional_numeric(value: Any) -> str | None:
    rendered = str(value or "")
    return rendered if rendered.isdigit() else None
