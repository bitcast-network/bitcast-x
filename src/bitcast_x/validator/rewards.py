"""Freeze accepted scores and derive shadow emission weights."""

import logging
from collections.abc import Collection
from datetime import UTC, datetime, timedelta

import numpy as np
from numpy.typing import NDArray

from bitcast_x.campaigns import CampaignFeed, CampaignRecord, uses_featured_engagement_band
from bitcast_x.errors import ReconciliationUnavailableError
from bitcast_x.pricing import PricingSnapshot
from bitcast_x.protocol import AttributionResult
from bitcast_x.rewards import (
    FeaturedTweetCandidate,
    RewardCampaign,
    RewardTweet,
    TweetReward,
    WeightAllocation,
    allocate_floor_first_weights,
    apply_v2_featured_bonus,
    apply_v2_performance_bonus,
    assign_tweets_with_reasons,
    calculate_tweet_floors,
    reward_decisions,
    select_v2_featured_tweet,
)
from bitcast_x.validator.scoring import AttributionScorer, ScoredAttribution
from bitcast_x.validator.store import ValidatorStore

LOGGER = logging.getLogger(__name__)

FEATURED_TWEET_LEAD_TIME = timedelta(days=1)


def featured_tweet_selection_due(campaign: CampaignRecord, *, now: datetime) -> bool:
    """Return whether the creator-visible featured selection should be pinned."""

    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be timezone-aware")
    threshold = max(campaign.opens_at, campaign.closes_at - FEATURED_TWEET_LEAD_TIME)
    return now.astimezone(UTC) >= threshold


def _preview_assignment(
    campaign: CampaignRecord,
    scored: list[ScoredAttribution],
) -> tuple[RewardCampaign, set[str]]:
    candidate = RewardCampaign(
        campaign_id=campaign.access.campaign_id,
        reward_pool_usd=float(campaign.reward_pool_usd),
        max_tweets_per_creator=campaign.max_tweets_per_creator,
        tweets=tuple(
            _reward_tweet(campaign, item)
            for item in scored
            if item.attribution.campaign_id == campaign.access.campaign_id
            and item.attribution.miner_hotkey is not None
            and item.meets_brief
        ),
        featured_engagement_band=uses_featured_engagement_band(campaign),
    )
    assigned = assign_tweets_with_reasons([candidate]).assigned[candidate.campaign_id]
    return candidate, assigned


def preview_featured_candidate(
    campaign: CampaignRecord,
    scored: list[ScoredAttribution],
) -> FeaturedTweetCandidate | None:
    """Select a deterministic candidate from the current preview assignment."""

    candidate, assigned = _preview_assignment(campaign, scored)
    return select_v2_featured_tweet(candidate, assigned)


def preview_performance_rewards(
    campaign: CampaignRecord,
    scored: list[ScoredAttribution],
    *,
    featured_tweet_id: str | None = None,
) -> list[TweetReward]:
    """Build mutable zero-dollar bonus metadata for a pre-close preview.

    Preview assignment is intentionally scoped to the current campaign. It
    applies the campaign's per-creator cap and performance formula without
    freezing global assignment or payout economics. A separately pinned
    featured tweet can be replayed into every later preview.
    """

    candidate, assigned = _preview_assignment(campaign, scored)
    adjusted = apply_v2_performance_bonus(candidate, assigned)
    if featured_tweet_id is not None:
        adjusted = apply_v2_featured_bonus(adjusted, assigned, featured_tweet_id)
    return [
        TweetReward(
            campaign_id=item.campaign_id,
            tweet_id=item.tweet_id,
            creator_x_id=item.creator_x_id,
            miner_hotkey=item.miner_hotkey,
            score=item.score,
            daily_usd_floor=0.0,
            performance_bonus_pct=item.performance_bonus_pct,
            performance_bonus_breakdown=item.performance_bonus_breakdown,
            featured_tweet_bonus=item.featured_tweet_bonus,
            featured_tweet_id=item.featured_tweet_id,
        )
        for item in adjusted.tweets
        if item.tweet_id in assigned
    ]


def active_emission_campaigns(
    store: ValidatorStore, feed: CampaignFeed, block: int
) -> list[CampaignRecord]:
    """Return campaigns whose emission window contains ``block``.

    Frozen campaigns come first (by ID), overlaid by the feed's records in feed
    order. That order fixes the float summation order of the weight vector, so
    callers that need another order sort the result themselves.
    """

    records = {item.access.campaign_id: item for item in store.reconciled_campaigns()}
    records.update({item.access.campaign_id: item for item in feed.campaigns})
    return [
        campaign
        for campaign in records.values()
        if campaign.emission_start_block is not None
        and campaign.emission_end_block is not None
        and campaign.emission_start_block <= block <= campaign.emission_end_block
    ]


class RewardCoordinator:
    """Bridge frozen attribution into seven-day floor-first miner weights."""

    def __init__(self, store: ValidatorStore, scorer: AttributionScorer) -> None:
        self.store = store
        self._scorer = scorer
        self._completed_campaign_ids: frozenset[str] | None = None
        self._last_allocation: WeightAllocation | None = None

    @property
    def last_allocation(self) -> WeightAllocation | None:
        """Return the floor/surplus breakdown behind the latest weight vector."""

        return self._last_allocation

    @property
    def completed_campaign_ids(self) -> frozenset[str]:
        """Return campaigns successfully scored during the latest feed cycle."""

        return self._completed_campaign_ids or frozenset()

    async def freeze_scores(
        self,
        feed: CampaignFeed,
        attributions: list[AttributionResult],
        *,
        block: int,
        reconciled_campaign_ids: Collection[str] | None = None,
    ) -> list[ScoredAttribution]:
        """Fetch mutable engagement evidence once per campaign snapshot, then reuse it."""

        output: list[ScoredAttribution] = []
        completed_campaign_ids: set[str] = set()
        self._completed_campaign_ids = frozenset()
        for campaign in sorted(feed.campaigns, key=lambda item: item.access.campaign_id):
            campaign_id = campaign.access.campaign_id
            existing = (
                self.store.scored_reconciliation(campaign_id)
                if self.store.campaign_finalized(campaign_id)
                else None
            )
            if existing is not None:
                output.extend(existing)
                completed_campaign_ids.add(campaign_id)
                continue
            reconciled = (
                campaign_id in reconciled_campaign_ids
                if reconciled_campaign_ids is not None
                else self.store.campaign_reconciled(campaign_id)
            )
            if not reconciled:
                continue
            campaign_results = [item for item in attributions if item.campaign_id == campaign_id]
            try:
                scored = await self._scorer.score(
                    feed,
                    campaign_results,
                    defer_unavailable_tweets=campaign.evidence_grace_ended(block),
                )
            except ReconciliationUnavailableError as exc:
                LOGGER.warning(
                    "final scoring deferred campaign=%s error=%s",
                    campaign_id,
                    exc,
                )
                continue
            self.store.persist_scores(campaign_id, scored)
            output.extend(scored)
            completed_campaign_ids.add(campaign_id)
        self._completed_campaign_ids = frozenset(completed_campaign_ids)
        return output

    def shadow_weights(
        self,
        feed: CampaignFeed,
        scored: list[ScoredAttribution],
        *,
        block: int,
        hotkey_to_uid: dict[str, int],
        uids: list[int],
        persist: bool = True,
        pricing: PricingSnapshot | None = None,
    ) -> tuple[dict[int, float], list[TweetReward]]:
        """Calculate and audit the current vector without an on-chain write.

        ``pricing`` converts USD floors into weight. Without it every miner is
        weighted in floor proportions and no surplus is donated.
        """

        by_campaign: dict[str, list[ScoredAttribution]] = {}
        for item in scored:
            by_campaign.setdefault(item.attribution.campaign_id, []).append(item)
        frozen_floors: list[TweetReward] = []
        pending: list[tuple[CampaignRecord, RewardCampaign]] = []
        for campaign in active_emission_campaigns(self.store, feed, block):
            campaign_id = campaign.access.campaign_id
            campaign_json = campaign.model_dump_json()
            frozen = self.store.campaign_rewards(campaign_id, campaign_json)
            if frozen is not None:
                frozen_floors.extend(frozen[0])
                continue
            if campaign_id not in by_campaign:
                stored_scores = (
                    self.store.scored_reconciliation(campaign_id)
                    if self.store.campaign_finalized(campaign_id)
                    else None
                )
                if stored_scores is None:
                    if not self._completed(campaign_id):
                        continue
                    stored_scores = []
                by_campaign[campaign_id] = stored_scores
            tweets = tuple(
                _reward_tweet(campaign, item)
                for item in by_campaign.get(campaign_id, [])
                if item.attribution.miner_hotkey is not None and item.meets_brief
            )
            pending.append(
                (
                    campaign,
                    RewardCampaign(
                        campaign_id=campaign_id,
                        reward_pool_usd=float(campaign.reward_pool_usd),
                        max_tweets_per_creator=campaign.max_tweets_per_creator,
                        tweets=tweets,
                        featured_engagement_band=uses_featured_engagement_band(campaign),
                    ),
                )
            )
        pending_campaigns = [item[1] for item in pending]
        outcome = assign_tweets_with_reasons(
            pending_campaigns,
            committed_tweet_ids=self.store.rewarded_tweet_ids(),
        )
        bonus_campaigns: list[RewardCampaign] = []
        for reward_campaign in pending_campaigns:
            assigned = outcome.assigned[reward_campaign.campaign_id]
            adjusted = apply_v2_performance_bonus(reward_campaign, assigned)
            featured_tweet_id = self._featured_tweet_id(reward_campaign, assigned)
            if featured_tweet_id is not None:
                adjusted = apply_v2_featured_bonus(adjusted, assigned, featured_tweet_id)
            bonus_campaigns.append(adjusted)
        new_floors = calculate_tweet_floors(bonus_campaigns, outcome.assigned)
        decisions = reward_decisions(bonus_campaigns, outcome, new_floors)
        for campaign, reward_campaign in pending:
            campaign_id = reward_campaign.campaign_id
            self.store.persist_campaign_rewards(
                snapshot_id=feed.snapshot_id,
                campaign_id=campaign_id,
                campaign_json=campaign.model_dump_json(),
                rewards=[item for item in new_floors if item.campaign_id == campaign_id],
                decisions=[item for item in decisions if item.campaign_id == campaign_id],
            )
        floors = frozen_floors + new_floors
        allocation = allocate_floor_first_weights(
            floors,
            hotkey_to_uid,
            uids,
            emission_value_usd=pricing.emission_value_usd if pricing is not None else None,
            surplus_beneficiaries=self.store.surplus_beneficiaries(through_block=block),
        )
        self._last_allocation = allocation
        _log_allocation(allocation, block=block, priced=pricing is not None)
        weights = {uid: float(allocation.weights[index]) for index, uid in enumerate(uids)}
        if persist:
            self.store.persist_shadow_weights(block, feed.snapshot_id, weights)
        return weights, floors

    def _featured_tweet_id(
        self,
        campaign: RewardCampaign,
        assigned_tweet_ids: set[str],
    ) -> str | None:
        """Return the featured tweet to reward at settlement.

        The tweet pinned before close is honored while it remains an eligible
        tweet of the campaign. A pin that no longer qualifies (for example after
        a campaign edit) is dropped rather than replaced, so the announced
        feature never changes to a different tweet. Without a pin, the
        selection is made from final data.
        """

        selection = self.store.featured_tweet_selection(campaign.campaign_id)
        if selection is None:
            candidate = select_v2_featured_tweet(campaign, assigned_tweet_ids)
            return candidate.tweet_id if candidate is not None else None
        if any(tweet.tweet_id == selection.tweet_id for tweet in campaign.tweets):
            return selection.tweet_id
        LOGGER.warning(
            "pinned featured tweet is not an eligible tweet at settlement; "
            "settling without featured bonus campaign=%s tweet=%s",
            campaign.campaign_id,
            selection.tweet_id,
        )
        return None

    def pending_reward_campaign_ids(
        self,
        feed: CampaignFeed,
        *,
        block: int,
    ) -> tuple[str, ...]:
        """Return active campaigns whose final economics are not frozen yet."""

        return tuple(
            sorted(
                campaign.access.campaign_id
                for campaign in active_emission_campaigns(self.store, feed, block)
                if not self._completed(campaign.access.campaign_id)
                and self.store.campaign_rewards(
                    campaign.access.campaign_id, campaign.model_dump_json()
                )
                is None
            )
        )

    def _completed(self, campaign_id: str) -> bool:
        """Return whether the campaign was scored in this cycle (or, before any, stored)."""

        if self._completed_campaign_ids is None:
            return self.store.campaign_reconciled(campaign_id)
        return campaign_id in self._completed_campaign_ids


def allocation_record(
    allocation: WeightAllocation,
    uids: list[int],
    pricing: PricingSnapshot | None,
) -> dict[str, object]:
    """Return a JSON-ready audit record of one block's floor-first allocation."""

    def by_uid(values: NDArray[np.float64]) -> dict[str, float]:
        return {str(uid): float(value) for uid, value in zip(uids, values, strict=True) if value}

    return {
        "pricing": (
            {
                "daily_miner_alpha": pricing.daily_miner_alpha,
                "alpha_price_tao": pricing.alpha_price_tao,
                "tao_price_usd": pricing.tao_price_usd,
                "tao_price_block": pricing.tao_price_block,
            }
            if pricing is not None
            else None
        ),
        "emission_value_usd": allocation.emission_value_usd,
        "total_floors_usd": allocation.total_floors_usd,
        "funding_ratio": allocation.funding_ratio,
        "floor_weights": by_uid(allocation.floor_weights),
        "surplus_weights": by_uid(allocation.surplus_weights),
        "donated_weights": by_uid(allocation.donated_weights),
    }


def _log_allocation(allocation: WeightAllocation, *, block: int, priced: bool) -> None:
    if allocation.total_floors_usd <= 0:
        return
    if not priced:
        LOGGER.warning(
            "pricing unavailable; weights follow floor proportions block=%s total_floors_usd=%.2f",
            block,
            allocation.total_floors_usd,
        )
        return
    LOGGER.info(
        "floor-first weights block=%s emission_value_usd=%.2f total_floors_usd=%.2f "
        "funding_ratio=%.4f surplus_weight=%.6f donated_weight=%.6f",
        block,
        allocation.emission_value_usd or 0.0,
        allocation.total_floors_usd,
        allocation.funding_ratio or 0.0,
        float(allocation.surplus_weights.sum()),
        float(allocation.donated_weights.sum()),
    )


def _reward_tweet(
    campaign: CampaignRecord,
    item: ScoredAttribution,
) -> RewardTweet:
    return RewardTweet(
        campaign_id=campaign.access.campaign_id,
        tweet_id=item.attribution.tweet_id,
        creator_x_id=item.tweet.author_x_id,
        miner_hotkey=item.attribution.miner_hotkey or "",
        score=item.score,
        author_username=item.tweet.author,
        followers_count=item.author_followers_count,
        views_count=item.tweet.views_count,
        favorite_count=item.tweet.favorite_count,
        retweet_count=item.tweet.retweet_count,
        reply_count=item.tweet.reply_count,
        quote_count=item.tweet.quote_count,
        bookmark_count=item.tweet.bookmark_count,
        engagement_usernames=() if item.scoring_by_x_id else item.engagements,
        engagement_x_ids=item.engagements if item.scoring_by_x_id else (),
        scoring_by_x_id=item.scoring_by_x_id,
    )
