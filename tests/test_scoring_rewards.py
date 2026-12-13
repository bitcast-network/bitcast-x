"""Bit-identical v2 scoring math and floor-first emission economics."""

import numpy as np
import pytest
from pytest import approx

from bitcast_x.rewards import (
    RewardCampaign,
    RewardTweet,
    TweetReward,
    allocate_floor_first_weights,
    apply_v2_featured_bonus,
    apply_v2_performance_bonus,
    assign_tweets_with_reasons,
    calculate_tweet_floors,
    select_v2_featured_tweet,
)
from bitcast_x.scoring import calculate_tweet_score


def test_v2_engagement_score_fixture_is_exact() -> None:
    considered = {"alice": 10.0, "bob": 5.5, "carol": 2.0, "dave": 1.25}
    relationships = {
        ("alice", "bob"): 7.0,
        ("bob", "alice"): 9.0,
        ("carol", "alice"): 4.0,
        ("dave", "bob"): 0.5,
    }

    score, details = calculate_tweet_score(
        {"bob": "retweet", "carol": "quote"},
        author_influence=10.0,
        author="alice",
        considered_accounts=considered,
        relationships=relationships,
    )

    assert score == 23.05
    assert [item.model_dump() for item in details] == [
        {
            "username": "bob",
            "influence_score": 5.5,
            "engagement_type": "retweet",
            "relationship_score": 9.0,
            "scale_factor": 0.2,
            "weighted_contribution": 1.1,
        },
        {
            "username": "carol",
            "influence_score": 2.0,
            "engagement_type": "quote",
            "relationship_score": 4.0,
            "scale_factor": 0.325,
            "weighted_contribution": 1.95,
        },
    ]


def fixture_campaigns() -> list[RewardCampaign]:
    return [
        RewardCampaign(
            campaign_id="brief_a",
            reward_pool_usd=700.0,
            max_tweets_per_creator=2,
            tweets=tuple(
                RewardTweet("brief_a", tweet_id, author, miner, score)
                for tweet_id, author, miner, score in [
                    ("t1", "alice", "miner-a", 12.345678),
                    ("t2", "alice", "miner-a", 8.11),
                    ("t3", "bob", "miner-b", 5.0),
                    ("t4", "alice", "miner-a", 2.25),
                    ("t5", "ghost", "miner-c", 4.0),
                ]
            ),
        ),
        RewardCampaign(
            campaign_id="brief_b",
            reward_pool_usd=350.0,
            max_tweets_per_creator=None,
            tweets=tuple(
                RewardTweet("brief_b", tweet_id, author, miner, score)
                for tweet_id, author, miner, score in [
                    ("t2", "alice", "miner-a", 8.11),
                    ("t6", "carol", "miner-c", 9.5),
                    ("t7", "dave", "miner-d", 0.75),
                ]
            ),
        ),
    ]


def test_v2_assignment_and_floor_fixture_remain_exact() -> None:
    campaigns = fixture_campaigns()

    assignments = assign_tweets_with_reasons(campaigns, committed_tweet_ids={"t9"}).assigned
    floors = calculate_tweet_floors(campaigns, assignments)

    assert {key: sorted(value) for key, value in assignments.items()} == {
        "brief_a": ["t1", "t2", "t3", "t5"],
        "brief_b": ["t6", "t7"],
    }
    by_miner: dict[str, float] = {}
    for reward in floors:
        by_miner[reward.miner_hotkey] = (
            by_miner.get(reward.miner_hotkey, 0.0) + reward.daily_usd_floor
        )
    assert by_miner == {
        "miner-a": 62.95151594004601,
        "miner-b": 19.865300478352125,
        # v2 dropped the unmapped ghost author; v3 correctly routes that same
        # frozen floor through the attributed miner hotkey instead.
        "miner-c": 59.129986253251715,
        "miner-d": 8.053197328350144,
    }


def test_unpriced_weights_split_all_emissions_in_floor_proportions() -> None:
    campaigns = fixture_campaigns()

    hotkey_uid = {"miner-a": 3, "miner-b": 4, "miner-c": 5, "miner-d": 7}
    floors = calculate_tweet_floors(campaigns, assign_tweets_with_reasons(campaigns).assigned)
    weights = allocate_floor_first_weights(
        floors, hotkey_uid, [0, 3, 4, 5, 7, 9], emission_value_usd=None
    ).weights
    totals: dict[int, float] = {3: 0.0, 4: 0.0, 5: 0.0, 7: 0.0}
    for reward in floors:
        totals[hotkey_uid[reward.miner_hotkey]] += reward.daily_usd_floor
    expected_floors = np.array(
        [
            0.0,
            totals[3],
            totals[4],
            totals[5],
            totals[7],
            0.0,
        ],
        dtype=np.float64,
    )
    expected = expected_floors / expected_floors.sum()

    assert np.array_equal(weights, expected)
    assert np.isclose(weights.sum(), 1.0)
    assert weights[0] == 0.0


def test_v2_performance_then_featured_bonus_fixture_is_exact() -> None:
    campaign = RewardCampaign(
        campaign_id="campaign",
        reward_pool_usd=700,
        max_tweets_per_creator=None,
        tweets=(
            RewardTweet(
                "campaign",
                "t1",
                "1",
                "miner-a",
                2.0,
                author_username="alice",
                followers_count=500,
                views_count=1000,
                favorite_count=50,
            ),
            RewardTweet(
                "campaign",
                "t2",
                "2",
                "miner-b",
                1.0,
                author_username="bob",
                followers_count=500,
                views_count=500,
                favorite_count=25,
                engagement_usernames=("alice",),
            ),
        ),
    )

    assigned = {"t1", "t2"}
    selection = select_v2_featured_tweet(campaign, assigned)
    assert selection is not None
    adjusted = apply_v2_featured_bonus(
        apply_v2_performance_bonus(campaign, assigned), assigned, selection.tweet_id
    )

    first, second = adjusted.tweets
    assert first.performance_bonus_pct == 20.0
    assert first.performance_bonus_breakdown == {
        "views": 5.0,
        "views_per_follower": 5.0,
        "total_engagements": 5.0,
        "engagement_per_view": 5.0,
    }
    assert second.performance_bonus_pct == 12.5
    assert first.featured_tweet_id == second.featured_tweet_id == "t2"
    assert first.featured_tweet_bonus is second.featured_tweet_bonus is True
    assert first.score == 2.52
    assert second.score == 1.1812500000000001


def test_featured_draw_excludes_tweets_outside_engagement_band() -> None:
    def tweet(tweet_id: str, views: int, likes: int) -> RewardTweet:
        return RewardTweet(
            "campaign", tweet_id, tweet_id, "miner", 1.0, views_count=views, favorite_count=likes
        )

    campaign = RewardCampaign(
        campaign_id="campaign",
        reward_pool_usd=700,
        max_tweets_per_creator=None,
        tweets=(
            tweet("inflated_views", 44_000, 55),
            tweet("reply_pod", 2_000, 200),
            tweet("normal", 3_000, 60),
            tweet("at_floor", 1_000, 5),
            tweet("at_ceiling", 1_000, 80),
            tweet("small_high_rate", 300, 30),
        ),
    )
    every_tweet = {item.tweet_id for item in campaign.tweets}

    selection = select_v2_featured_tweet(campaign, every_tweet)

    assert selection is not None
    assert selection.selection_pool == ("normal", "at_ceiling", "at_floor", "small_high_rate")
    assert select_v2_featured_tweet(campaign, {"inflated_views", "reply_pod"}) is None


def test_identity_featured_bonus_does_not_follow_reused_handle() -> None:
    campaign = RewardCampaign(
        campaign_id="campaign",
        reward_pool_usd=700,
        max_tweets_per_creator=None,
        tweets=(
            RewardTweet(
                "campaign",
                "t1",
                "1",
                "miner",
                10,
                author_username="author",
                engagement_x_ids=("2",),
                scoring_by_x_id=True,
            ),
            RewardTweet(
                "campaign",
                "t2",
                "2",
                "miner",
                10,
                author_username="renamed",
                scoring_by_x_id=True,
            ),
            RewardTweet(
                "campaign",
                "t3",
                "3",
                "miner",
                10,
                author_username="old_handle",
                scoring_by_x_id=True,
            ),
        ),
    )
    result = apply_v2_featured_bonus(campaign, {"t1", "t2", "t3"}, "t1")
    assert [tweet.featured_tweet_bonus for tweet in result.tweets] == [True, True, False]


def _tweet_reward(
    campaign_id: str,
    tweet_id: str,
    miner_hotkey: str,
    *,
    score: float,
    daily_usd_floor: float,
) -> TweetReward:
    return TweetReward(
        campaign_id=campaign_id,
        tweet_id=tweet_id,
        creator_x_id=tweet_id,
        miner_hotkey=miner_hotkey,
        score=score,
        daily_usd_floor=daily_usd_floor,
    )


# Miner a carries most of the floor; miner b carries most of the score.
FLOOR_VS_SCORE = [
    _tweet_reward("c1", "t1", "miner-a", score=10.0, daily_usd_floor=90.0),
    _tweet_reward("c1", "t2", "miner-a", score=10.0, daily_usd_floor=90.0),
    _tweet_reward("c2", "t3", "miner-b", score=80.0, daily_usd_floor=20.0),
]
# Attribution storage re-rows the same match once per validator run; the
# duplicate must double neither its floor nor its score.
REPEATED_MATCH = [
    _tweet_reward("c1", "t1", "miner-a", score=30.0, daily_usd_floor=50.0),
    _tweet_reward("c1", "t1", "miner-a", score=30.0, daily_usd_floor=50.0),
    _tweet_reward("c2", "t2", "miner-b", score=30.0, daily_usd_floor=50.0),
]
MINERS = {"miner-a": 1, "miner-b": 2}


@pytest.mark.parametrize(
    ("rewards", "emission_value_usd", "expected", "funding_ratio"),
    [
        pytest.param(
            FLOOR_VS_SCORE,
            1000.0,
            # Floors are $180/$20, so 115% of them is $207/$23 of the $1000 emission; the 0.77
            # remainder goes to miner a for the larger floors even though b has the larger score.
            approx([0.0, 0.207 + 0.77, 0.023]),
            1.0,
            id="paid-floors-then-remainder-to-largest-floors",
        ),
        pytest.param(
            FLOOR_VS_SCORE,
            230.0,
            approx([0.0, 0.9, 0.1]),
            1.0,
            id="exactly-funded-paid-floors-leave-no-remainder",
        ),
        pytest.param(
            FLOOR_VS_SCORE,
            220.0,
            # Emission covers the $200 full floors but not the $230 paid floors: a shortfall,
            # so floors are paid pro rata and the top miner gets no remainder.
            approx([0.0, 0.9, 0.1]),
            220.0 / 230.0,
            id="emission-between-full-and-paid-floors-is-a-shortfall",
        ),
        pytest.param(
            FLOOR_VS_SCORE,
            115.0,
            approx([0.0, 0.9, 0.1]),
            0.5,
            id="shortfall-pays-floors-pro-rata",
        ),
        pytest.param(
            FLOOR_VS_SCORE,
            None,
            approx([0.0, 0.9, 0.1]),
            None,
            id="unpriced-weights-follow-floor-proportions",
        ),
        pytest.param(
            REPEATED_MATCH,
            115.0,
            # Counted twice, miner a's floors would be $100 against b's $50.
            approx([0.0, 0.5, 0.5]),
            1.0,
            id="duplicate-match-counts-once",
        ),
    ],
)
def test_floor_first_weights(
    rewards: list[TweetReward],
    emission_value_usd: float | None,
    expected: object,
    funding_ratio: float | None,
) -> None:
    allocation = allocate_floor_first_weights(
        rewards, MINERS, [0, 1, 2], emission_value_usd=emission_value_usd
    )

    assert allocation.weights.tolist() == expected
    assert allocation.weights.sum() == approx(1.0)
    assert allocation.funding_ratio == (
        approx(funding_ratio) if funding_ratio is not None else None
    )
    assert not allocation.donated_weights.any()


def test_every_miner_is_paid_its_floor_multiple_in_usd() -> None:
    allocation = allocate_floor_first_weights(
        FLOOR_VS_SCORE, MINERS, [0, 1, 2], emission_value_usd=1000.0
    )

    assert allocation.weights[1] * 1000.0 == approx(977.0)
    assert allocation.weights[2] * 1000.0 == approx(23.0)
    assert allocation.total_floors_usd == 200.0
    # Each miner's floor weight is 100% of its floors; its 15% bonus, and the top miner's
    # remainder, are surplus.
    assert allocation.floor_weights.tolist() == approx([0.0, 0.18, 0.02])
    assert allocation.surplus_weights.tolist() == approx([0.0, 0.027 + 0.77, 0.003])


def test_tied_largest_floors_give_the_remainder_to_the_lowest_uid() -> None:
    allocation = allocate_floor_first_weights(
        [
            _tweet_reward("c1", "t1", "miner-a", score=10.0, daily_usd_floor=50.0),
            _tweet_reward("c2", "t2", "miner-b", score=90.0, daily_usd_floor=50.0),
        ],
        {"miner-a": 5, "miner-b": 3},
        [0, 5, 3],
        emission_value_usd=1000.0,
    )

    assert allocation.weights.tolist() == approx([0.0, 0.0575, 0.0575 + 0.885])


@pytest.mark.parametrize("emission_value_usd", [None, 1000.0])
def test_no_productive_content_burns(emission_value_usd: float | None) -> None:
    allocation = allocate_floor_first_weights(
        [], MINERS, [0, 1, 2], emission_value_usd=emission_value_usd
    )

    assert allocation.weights.tolist() == [1.0, 0.0, 0.0]
    assert allocation.funding_ratio is None


@pytest.mark.parametrize("emission_value_usd", [0.0, -1.0])
def test_non_positive_emission_value_is_rejected(emission_value_usd: float) -> None:
    with pytest.raises(ValueError):
        allocate_floor_first_weights(
            FLOOR_VS_SCORE, MINERS, [0, 1, 2], emission_value_usd=emission_value_usd
        )


@pytest.mark.parametrize(
    ("beneficiaries", "hotkey_to_uid", "expected", "donated"),
    [
        pytest.param(
            {"miner-a": "miner-b"},
            MINERS,
            # Top miner a keeps its $180 floors and gives its $27 bonus and 0.77 remainder away.
            approx([0.0, 0.18, 0.023 + 0.797]),
            approx([0.0, 0.797, 0.0]),
            id="top-miner-keeps-floors-and-gives-bonus-and-remainder",
        ),
        pytest.param(
            {"miner-a": "owner"},
            {**MINERS, "owner": 0},
            approx([0.797, 0.18, 0.023]),
            approx([0.0, 0.797, 0.0]),
            id="burn-uid-can-receive-surplus",
        ),
        pytest.param(
            {"miner-b": "miner-a"},
            MINERS,
            # Miner b keeps its $20 floors and gives its $3 bonus away.
            approx([0.0, 0.98, 0.02]),
            approx([0.0, 0.0, 0.003]),
            id="other-miner-gives-its-bonus",
        ),
        pytest.param(
            {"miner-a": "miner-b", "miner-b": "miner-a"},
            MINERS,
            # Each donation moves only the donor's own surplus, never one received.
            approx([0.0, 0.18 + 0.003, 0.02 + 0.797]),
            approx([0.0, 0.797, 0.003]),
            id="cycle-moves-each-surplus-once",
        ),
        pytest.param(
            {"miner-a": "unregistered"},
            MINERS,
            approx([0.0, 0.977, 0.023]),
            approx([0.0, 0.0, 0.0]),
            id="unregistered-beneficiary-leaves-surplus-with-donor",
        ),
        pytest.param(
            {"miner-a": "miner-a"},
            MINERS,
            approx([0.0, 0.977, 0.023]),
            approx([0.0, 0.0, 0.0]),
            id="self-designation-is-ignored",
        ),
    ],
)
def test_surplus_beneficiaries_receive_donor_surplus(
    beneficiaries: dict[str, str],
    hotkey_to_uid: dict[str, int],
    expected: object,
    donated: object,
) -> None:
    allocation = allocate_floor_first_weights(
        FLOOR_VS_SCORE,
        hotkey_to_uid,
        [0, 1, 2],
        emission_value_usd=1000.0,
        surplus_beneficiaries=beneficiaries,
    )

    assert allocation.weights.tolist() == expected
    assert allocation.donated_weights.tolist() == donated
    assert allocation.weights.sum() == approx(1.0)


def test_partial_bonus_beyond_full_floors_is_surplus() -> None:
    # $220 covers the $200 floors but not the $230 paid floors, so each miner is paid 110% of
    # its floors pro rata; miner b's $2 beyond its $20 floors is surplus it can give away.
    allocation = allocate_floor_first_weights(
        FLOOR_VS_SCORE,
        MINERS,
        [0, 1, 2],
        emission_value_usd=220.0,
        surplus_beneficiaries={"miner-b": "miner-a"},
    )

    assert allocation.floor_weights.tolist() == approx([0.0, 180 / 220, 20 / 220])
    assert allocation.donated_weights.tolist() == approx([0.0, 0.0, 2 / 220])
    assert allocation.weights.tolist() == approx([0.0, 0.9 + 2 / 220, 0.1 - 2 / 220])


@pytest.mark.parametrize("emission_value_usd", [None, 115.0])
def test_nothing_is_donated_without_a_surplus(emission_value_usd: float | None) -> None:
    allocation = allocate_floor_first_weights(
        FLOOR_VS_SCORE,
        MINERS,
        [0, 1, 2],
        emission_value_usd=emission_value_usd,
        surplus_beneficiaries={"miner-a": "miner-b"},
    )

    assert allocation.weights.tolist() == approx([0.0, 0.9, 0.1])
    assert not allocation.donated_weights.any()
