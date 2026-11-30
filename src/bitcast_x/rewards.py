"""Finalized seven-day campaign floors and floor-first emission weights."""

import hashlib
import logging
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Protocol, cast

import numpy as np
from numpy.typing import NDArray
from pydantic import BaseModel, ConfigDict

from bitcast_x.protocol import AttributionReason

REWARD_SMOOTHING_EXPONENT = 0.65
EMISSIONS_PERIOD_DAYS = 7
PERFORMANCE_BONUS_PER_METRIC = 0.05
FEATURED_MULTIPLIER = 1.05
FEATURED_TOP_N = 5
# A featured tweet's (likes + reposts + replies + quotes) / views must lie in this band. Below it,
# views far outrun interaction; above it, from FEATURED_MAX_RATE_MIN_VIEWS views, replies or likes
# are padded. Small tweets are exempt from the ceiling because their rate is noise.
FEATURED_MIN_ENGAGEMENT_RATE = 0.005
FEATURED_MAX_ENGAGEMENT_RATE = 0.08
FEATURED_MAX_RATE_MIN_VIEWS = 500
# Share of its USD floors each miner is paid before the remainder goes to the top miner.
MINER_FLOOR_SHARE = 0.95

LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class RewardTweet:
    """One finalized attributed and scored tweet entering assignment."""

    campaign_id: str
    tweet_id: str
    creator_x_id: str
    miner_hotkey: str
    score: float
    author_username: str = ""
    followers_count: int = 0
    views_count: int = 0
    favorite_count: int = 0
    retweet_count: int = 0
    reply_count: int = 0
    quote_count: int = 0
    bookmark_count: int = 0
    engagement_usernames: tuple[str, ...] = ()
    engagement_x_ids: tuple[str, ...] = ()
    scoring_by_x_id: bool = False
    performance_bonus_pct: float = 0.0
    performance_bonus_breakdown: dict[str, float] | None = None
    featured_tweet_bonus: bool = False
    featured_tweet_id: str | None = None


@dataclass(frozen=True, slots=True)
class RewardCampaign:
    """One finalized campaign floor competing in the current emission day."""

    campaign_id: str
    reward_pool_usd: float
    max_tweets_per_creator: int | None
    tweets: tuple[RewardTweet, ...]
    featured_engagement_band: bool = False

    @property
    def daily_budget_usd(self) -> float:
        """Spread the frozen floor evenly over the existing seven-day state."""

        return self.reward_pool_usd / EMISSIONS_PERIOD_DAYS


@dataclass(frozen=True, slots=True)
class TweetReward:
    """Frozen per-tweet daily USD floor."""

    campaign_id: str
    tweet_id: str
    creator_x_id: str
    miner_hotkey: str
    score: float
    daily_usd_floor: float
    performance_bonus_pct: float = 0.0
    performance_bonus_breakdown: dict[str, float] | None = None
    featured_tweet_bonus: bool = False
    featured_tweet_id: str | None = None


class RewardDecision(BaseModel):
    """Frozen economic disposition after global assignment and campaign caps."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    campaign_id: str
    tweet_id: str
    miner_hotkey: str
    accepted: bool
    reason: AttributionReason
    daily_usd_floor: float = 0.0


@dataclass(frozen=True, slots=True)
class AssignmentOutcome:
    """Selected tweet IDs plus a deterministic reason for every candidate edge."""

    assigned: dict[str, set[str]]
    reasons: dict[tuple[str, str], AttributionReason]


@dataclass(frozen=True, slots=True)
class FeaturedTweetCandidate:
    """Deterministic featured tweet and the ranked pool it was selected from."""

    tweet_id: str
    selection_pool: tuple[str, ...]


def estimate_payouts(
    daily_budget: float,
    tweets: tuple[RewardTweet, ...],
) -> list[float]:
    """Mirror v2's pre-dedup proportional power-law split."""

    smoothed = [max(tweet.score, 0.0) ** REWARD_SMOOTHING_EXPONENT for tweet in tweets]
    total = sum(smoothed)
    if total <= 0:
        return [0.0] * len(tweets)
    # Parentheses preserve v2's float64 operation order exactly.
    return [daily_budget * (value / total) for value in smoothed]


def assign_tweets_with_reasons(
    campaigns: list[RewardCampaign],
    *,
    committed_tweet_ids: set[str] | None = None,
) -> AssignmentOutcome:
    """Assign globally while recording duplicates, caps, and non-positive scores."""

    assigned: dict[str, set[str]] = {campaign.campaign_id: set() for campaign in campaigns}
    reasons: dict[tuple[str, str], AttributionReason] = {}
    taken = set(committed_tweet_ids or set())
    counts: dict[tuple[str, str], int] = {}
    edges: list[tuple[float, str, str, str]] = []
    by_id = {campaign.campaign_id: campaign for campaign in campaigns}
    for campaign in campaigns:
        payouts = estimate_payouts(campaign.daily_budget_usd, campaign.tweets)
        for tweet, payout in zip(campaign.tweets, payouts, strict=True):
            if tweet.score <= 0:
                reasons[(campaign.campaign_id, tweet.tweet_id)] = (
                    AttributionReason.SCORE_BELOW_FLOOR
                )
                continue
            edges.append((payout, campaign.campaign_id, tweet.creator_x_id, tweet.tweet_id))
    edges.sort(key=lambda edge: (-edge[0], edge[1], edge[3]))
    for _payout, campaign_id, creator_x_id, tweet_id in edges:
        if tweet_id in taken:
            reasons[(campaign_id, tweet_id)] = AttributionReason.DUPLICATE_TWEET
            continue
        cap = by_id[campaign_id].max_tweets_per_creator
        key = (creator_x_id, campaign_id)
        if cap is not None and counts.get(key, 0) >= cap:
            reasons[(campaign_id, tweet_id)] = AttributionReason.CAMPAIGN_INELIGIBLE
            continue
        assigned[campaign_id].add(tweet_id)
        reasons[(campaign_id, tweet_id)] = AttributionReason.ACCEPTED
        taken.add(tweet_id)
        counts[key] = counts.get(key, 0) + 1
    return AssignmentOutcome(assigned=assigned, reasons=reasons)


def reward_decisions(
    campaigns: list[RewardCampaign],
    outcome: AssignmentOutcome,
    floors: list[TweetReward],
) -> list[RewardDecision]:
    """Materialize one auditable economic decision for every scored candidate."""

    floor_by_key = {(item.campaign_id, item.tweet_id): item.daily_usd_floor for item in floors}
    decisions: list[RewardDecision] = []
    for campaign in campaigns:
        for tweet in campaign.tweets:
            key = (campaign.campaign_id, tweet.tweet_id)
            reason = outcome.reasons[key]
            decisions.append(
                RewardDecision(
                    campaign_id=campaign.campaign_id,
                    tweet_id=tweet.tweet_id,
                    miner_hotkey=tweet.miner_hotkey,
                    accepted=reason is AttributionReason.ACCEPTED,
                    reason=reason,
                    daily_usd_floor=floor_by_key.get(key, 0.0),
                )
            )
    return sorted(decisions, key=lambda item: (item.campaign_id, item.tweet_id))


def calculate_tweet_floors(
    campaigns: list[RewardCampaign],
    assignments: dict[str, set[str]],
) -> list[TweetReward]:
    """Freeze v2's score^0.65 USD split after global assignment."""

    output: list[TweetReward] = []
    for campaign in campaigns:
        selected = tuple(
            tweet
            for tweet in campaign.tweets
            if tweet.tweet_id in assignments.get(campaign.campaign_id, set())
        )
        payouts = estimate_payouts(campaign.daily_budget_usd, selected)
        for tweet, payout in zip(selected, payouts, strict=True):
            output.append(
                TweetReward(
                    campaign_id=campaign.campaign_id,
                    tweet_id=tweet.tweet_id,
                    creator_x_id=tweet.creator_x_id,
                    miner_hotkey=tweet.miner_hotkey,
                    score=tweet.score,
                    daily_usd_floor=payout,
                    performance_bonus_pct=tweet.performance_bonus_pct,
                    performance_bonus_breakdown=tweet.performance_bonus_breakdown,
                    featured_tweet_bonus=tweet.featured_tweet_bonus,
                    featured_tweet_id=tweet.featured_tweet_id,
                )
            )
    return output


class EngagementCounts(Protocol):
    """Public counters shared by provider tweets and reward tweets."""

    @property
    def views_count(self) -> int: ...
    @property
    def favorite_count(self) -> int: ...
    @property
    def retweet_count(self) -> int: ...
    @property
    def reply_count(self) -> int: ...
    @property
    def quote_count(self) -> int: ...


def _featured_engagement_rate(tweet: EngagementCounts) -> float:
    """Return (likes + reposts + replies + quotes) per view, or 0.0 without views."""

    if tweet.views_count <= 0:
        return 0.0
    interactions = (
        tweet.favorite_count + tweet.retweet_count + tweet.reply_count + tweet.quote_count
    )
    return interactions / tweet.views_count


def _featured_engagement_eligible(tweet: EngagementCounts) -> bool:
    """Return whether a tweet's engagement rate lies in the featured band."""

    rate = _featured_engagement_rate(tweet)
    if rate < FEATURED_MIN_ENGAGEMENT_RATE:
        return False
    return tweet.views_count < FEATURED_MAX_RATE_MIN_VIEWS or rate <= FEATURED_MAX_ENGAGEMENT_RATE


def featured_selection_pool(
    tweets: Mapping[str, EngagementCounts],
    *,
    engagement_band: bool,
) -> tuple[str, ...]:
    """Return the most-viewed tweet IDs eligible for the featured draw, in rank order."""

    views = {
        tweet_id: tweet.views_count
        for tweet_id, tweet in tweets.items()
        if not engagement_band or _featured_engagement_eligible(tweet)
    }
    ranked = sorted(views, key=lambda tweet_id: (-views[tweet_id], tweet_id))
    return tuple(ranked[:FEATURED_TOP_N])


def select_v2_featured_tweet(
    campaign: RewardCampaign,
    assigned_tweet_ids: set[str],
) -> FeaturedTweetCandidate | None:
    """Select one tweet deterministically from the most-viewed eligible assigned tweets."""

    assigned = {
        tweet.tweet_id: tweet for tweet in campaign.tweets if tweet.tweet_id in assigned_tweet_ids
    }
    if campaign.featured_engagement_band:
        excluded = [
            tweet for tweet in assigned.values() if not _featured_engagement_eligible(tweet)
        ]
        if excluded:
            LOGGER.info(
                "event=featured_tweets_excluded campaign=%s tweets=%s",
                campaign.campaign_id,
                ",".join(
                    f"{tweet.tweet_id}:views={tweet.views_count}"
                    f":rate={_featured_engagement_rate(tweet):.4f}"
                    for tweet in excluded
                ),
            )
    pool = featured_selection_pool(assigned, engagement_band=campaign.featured_engagement_band)
    if not pool:
        return None
    digest = hashlib.sha256(",".join(sorted(pool)).encode()).digest()
    return FeaturedTweetCandidate(tweet_id=pool[digest[0] % len(pool)], selection_pool=pool)


def apply_v2_performance_bonus(
    campaign: RewardCampaign,
    assigned_tweet_ids: set[str],
) -> RewardCampaign:
    """Apply v2's four relative performance bonuses to an assigned subset."""

    selected = [tweet for tweet in campaign.tweets if tweet.tweet_id in assigned_tweet_ids]
    if not selected:
        return campaign
    metrics = [_performance_metrics(tweet) for tweet in selected]
    names = ("views", "views_per_follower", "total_engagements", "engagement_per_view")
    maxima = {name: max(metric[name] for metric in metrics) for name in names}
    adjusted: dict[str, RewardTweet] = {}
    for tweet, metric in zip(selected, metrics, strict=True):
        total_bonus = 0.0
        breakdown: dict[str, float] = {}
        for name in names:
            maximum = maxima[name]
            bonus = metric[name] / maximum * PERFORMANCE_BONUS_PER_METRIC if maximum > 0 else 0.0
            breakdown[name] = round(bonus * 100, 2)
            total_bonus += bonus
        adjusted[tweet.tweet_id] = replace(
            tweet,
            score=tweet.score * (1.0 + total_bonus),
            performance_bonus_pct=round(total_bonus * 100, 2),
            performance_bonus_breakdown=breakdown,
        )
    return replace(
        campaign, tweets=tuple(adjusted.get(tweet.tweet_id, tweet) for tweet in campaign.tweets)
    )


def apply_v2_featured_bonus(
    campaign: RewardCampaign,
    assigned_tweet_ids: set[str],
    featured_tweet_id: str,
) -> RewardCampaign:
    """Apply v2's featured bonus using an already selected, pinned tweet ID."""

    featured = next(
        (tweet for tweet in campaign.tweets if tweet.tweet_id == featured_tweet_id), None
    )
    if featured is None:
        return campaign
    if featured.scoring_by_x_id:
        bonus_accounts = set(featured.engagement_x_ids)
        bonus_accounts.add(featured.creator_x_id)
    else:
        bonus_accounts = {item.casefold() for item in featured.engagement_usernames}
        bonus_accounts.add(featured.author_username.casefold())
    adjusted: dict[str, RewardTweet] = {}
    for tweet in campaign.tweets:
        if tweet.tweet_id not in assigned_tweet_ids:
            continue
        identity = (
            tweet.creator_x_id if featured.scoring_by_x_id else tweet.author_username.casefold()
        )
        receives_bonus = identity in bonus_accounts
        adjusted[tweet.tweet_id] = replace(
            tweet,
            score=tweet.score * FEATURED_MULTIPLIER if receives_bonus else tweet.score,
            featured_tweet_bonus=receives_bonus,
            featured_tweet_id=featured_tweet_id,
        )
    return replace(
        campaign, tweets=tuple(adjusted.get(tweet.tweet_id, tweet) for tweet in campaign.tweets)
    )


def _performance_metrics(tweet: RewardTweet) -> dict[str, float]:
    views = tweet.views_count
    total_engagements = (
        tweet.favorite_count
        + tweet.retweet_count
        + tweet.reply_count
        + tweet.quote_count
        + tweet.bookmark_count
    )
    return {
        "views": float(views),
        "views_per_follower": views / tweet.followers_count if tweet.followers_count > 0 else 0.0,
        "total_engagements": float(total_engagements),
        "engagement_per_view": total_engagements / views if views > 0 else 0.0,
    }


@dataclass(frozen=True, slots=True)
class WeightAllocation:
    """Mechanism-1 weights by UID position, with their audit breakdown.

    ``floor_weights`` pay each miner ``MINER_FLOOR_SHARE`` of its floors and
    ``surplus_weights`` hold the remainder, which belongs to the top miner and
    already includes any donation: ``donated_weights`` is the surplus weight
    each UID gave to its beneficiary. ``funding_ratio`` is the share of the paid
    floors the emission covers. It and ``emission_value_usd`` are None when no
    pricing snapshot was available.
    """

    weights: NDArray[np.float64]
    floor_weights: NDArray[np.float64]
    surplus_weights: NDArray[np.float64]
    donated_weights: NDArray[np.float64]
    total_floors_usd: float
    emission_value_usd: float | None
    funding_ratio: float | None


def allocate_floor_first_weights(
    tweet_rewards: list[TweetReward],
    hotkey_to_uid: dict[str, int],
    uids: list[int],
    *,
    emission_value_usd: float | None,
    surplus_beneficiaries: Mapping[str, str] | None = None,
) -> WeightAllocation:
    """Pay every miner ``MINER_FLOOR_SHARE`` of its USD floors, the top miner the rest.

    A miner's floor weight is its paid floors divided by the emission value.
    The remainder left after those floors goes to the miner with the largest
    floors, the lowest UID winning a tie. When the paid floors reach the
    emission value (a shortfall) all weight is split pro rata by floors and
    there is no remainder. Without an emission value, all weight is split in
    floor proportions, which still covers paid floors whenever they are funded.

    A top miner with a registered surplus beneficiary gives the remainder to
    that hotkey. Donations move only the donor's own surplus, computed before
    any donation, so chains and cycles never pass weight on twice.
    """

    uid_to_index = {uid: index for index, uid in enumerate(uids)}
    floors = np.zeros(len(uids), dtype=np.float64)
    seen: set[tuple[str, str]] = set()
    for reward in tweet_rewards:
        # Attribution storage re-rows one (campaign, tweet) match per validator
        # run; weights must count each match once regardless of scan frequency.
        key = (reward.campaign_id, reward.tweet_id)
        if key in seen:
            continue
        seen.add(key)
        uid = hotkey_to_uid.get(reward.miner_hotkey)
        index = uid_to_index.get(uid) if uid is not None else None
        if index is not None:
            floors[index] += reward.daily_usd_floor
    total_floors = float(floors.sum())
    total_paid_floors = total_floors * MINER_FLOOR_SHARE
    zeros = np.zeros(len(uids), dtype=np.float64)
    if emission_value_usd is not None and emission_value_usd <= 0:
        raise ValueError("emission_value_usd must be positive")
    if total_floors <= 0:
        burn = _burn(uids)
        return WeightAllocation(
            weights=burn,
            floor_weights=zeros,
            surplus_weights=zeros,
            donated_weights=zeros,
            total_floors_usd=0.0,
            emission_value_usd=emission_value_usd,
            funding_ratio=None,
        )
    if emission_value_usd is None or emission_value_usd <= total_paid_floors:
        floor_shares = cast(NDArray[np.float64], floors / total_floors)
        return WeightAllocation(
            weights=floor_shares,
            floor_weights=floor_shares,
            surplus_weights=zeros,
            donated_weights=zeros,
            total_floors_usd=total_floors,
            emission_value_usd=emission_value_usd,
            funding_ratio=(
                emission_value_usd / total_paid_floors if emission_value_usd is not None else None
            ),
        )
    floor_weights = cast(NDArray[np.float64], floors * MINER_FLOOR_SHARE / emission_value_usd)
    # Every miner's floors are cut by the same share, so the largest floors earn the most.
    winner = min(np.flatnonzero(floors == floors.max()), key=lambda index: uids[index])
    surplus = zeros.copy()
    surplus[winner] = 1.0 - total_paid_floors / emission_value_usd
    donated = np.zeros(len(uids), dtype=np.float64)
    received = np.zeros(len(uids), dtype=np.float64)
    for donor_hotkey, beneficiary_hotkey in sorted((surplus_beneficiaries or {}).items()):
        donor_uid = hotkey_to_uid.get(donor_hotkey)
        beneficiary_uid = hotkey_to_uid.get(beneficiary_hotkey)
        donor = uid_to_index.get(donor_uid) if donor_uid is not None else None
        beneficiary = uid_to_index.get(beneficiary_uid) if beneficiary_uid is not None else None
        # An unregistered beneficiary leaves the surplus with its donor.
        if donor is None or beneficiary is None or donor == beneficiary:
            continue
        donated[donor] += surplus[donor]
        received[beneficiary] += surplus[donor]
    surplus_weights = surplus - donated + received
    combined = floor_weights + surplus_weights
    return WeightAllocation(
        weights=cast(NDArray[np.float64], combined / combined.sum()),
        floor_weights=floor_weights,
        surplus_weights=surplus_weights,
        donated_weights=donated,
        total_floors_usd=total_floors,
        emission_value_usd=emission_value_usd,
        funding_ratio=1.0,
    )


def _burn(uids: list[int]) -> NDArray[np.float64]:
    """Preserve the availability/no-content fallback: only UID 0 receives weight."""

    return np.array([1.0 if uid == 0 else 0.0 for uid in uids], dtype=np.float64)
