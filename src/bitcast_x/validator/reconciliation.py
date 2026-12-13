"""Replay verified history into deterministic open and exclusive attribution."""

import logging
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol

from bitcast_x.campaigns import (
    CampaignFeed,
    CampaignRecord,
    ecosystem_maps_for_campaign,
    eligible_creator_ids_for_campaign,
)
from bitcast_x.errors import ReconciliationUnavailableError
from bitcast_x.matcher import MatchCandidate, choose_match, normalize_match_text
from bitcast_x.protocol import (
    CREATOR_BINDING_ACTIVATION_BLOCK,
    MAX_ACTIVE_CLAIMS,
    AttributionReason,
    AttributionResult,
    ClaimEvent,
    CommitmentPosition,
    DraftReveal,
    SubmissionEvent,
    SurplusBeneficiaryEvent,
)
from bitcast_x.short_links import ShortLinkResolutionError, ShortLinkResolver
from bitcast_x.validator.store import ValidatorStore
from bitcast_x.x_provider import Tweet, XProvider

LOGGER = logging.getLogger(__name__)
SHORT_LINK_TOKEN = re.compile(r"(?<![\w/])https://t\.co/[A-Za-z0-9]+(?![A-Za-z0-9])")
# Punctuation around a word in post text, never part of the link itself.
_SURROUNDING_PUNCTUATION = re.compile(r"^[^\w/]+|[^\w/]+$")
# A link written out in full: a scheme, a ``www.`` host, or a bare domain with a
# letter TLD (optionally followed by a path, query or fragment). Plain words never are.
_WRITTEN_LINK = re.compile(
    r"(?:https?://|www\.)\S+|[\w-]+(?:\.[\w-]+)*\.[a-z]{2,}(?:[/?#]\S*)?",
    re.IGNORECASE,
)


def _normalize_link(value: str) -> str:
    """Casefold and drop the scheme and a leading ``www.``, keeping any leading slashes.

    A requirement written with or without the scheme, slashes or ``www.``
    (``https://www.a.io/x``, ``/www.a.io/x``, ``a.io/x``) and a path-only one (``/x/c``)
    all match a link in its ``//host/path`` form (:func:`_link_form`) as substrings.
    """

    normalized = value.casefold()
    for scheme in ("https:", "http:"):
        if normalized.startswith(scheme):
            normalized = normalized[len(scheme) :]
            break
    rest = normalized.lstrip("/")
    return normalized[: len(normalized) - len(rest)] + rest.removeprefix("www.")


def _link_form(value: str) -> str:
    """Return a link destination, with or without its scheme, as ``//host/path``."""

    return "//" + _normalize_link(value).lstrip("/")


class QualificationChecker(Protocol):
    """Historical financial-barrier decision used by reconciliation."""

    async def eligible(self, miner_hotkey: str, block: int) -> bool: ...


def _public_match_text(campaign: CampaignRecord) -> str:
    """Return every public content token that cannot prove private draft access."""

    parts = [
        campaign.display,
        campaign.brief,
        *campaign.required_terms,
        *campaign.inclusion_keywords,
    ]
    if campaign.tag is not None:
        parts.append(campaign.tag)
    if campaign.required_link is not None:
        parts.append(campaign.required_link)
    if campaign.quoted_tweet_id is not None:
        parts.extend(
            (
                campaign.quoted_tweet_id,
                f"https://x.com/i/status/{campaign.quoted_tweet_id}",
            )
        )
    return " ".join(parts)


@dataclass(frozen=True, slots=True)
class _LocatedClaim:
    claim: ClaimEvent
    miner_hotkey: str
    position: CommitmentPosition
    timestamp: datetime
    event_index: int
    history_start: CommitmentPosition | None

    @property
    def order(self) -> tuple[int, int, int, str]:
        return (
            self.position.block,
            self.position.extrinsic_index,
            self.event_index,
            self.claim.claim_id,
        )


@dataclass(frozen=True, slots=True)
class _LocatedSubmission:
    submission: SubmissionEvent
    position: CommitmentPosition
    timestamp: datetime
    event_index: int
    reveal: DraftReveal | None
    history_start: CommitmentPosition | None

    @property
    def order(self) -> tuple[int, int, int, str]:
        return (
            self.position.block,
            self.position.extrinsic_index,
            self.event_index,
            self.submission.submission_id,
        )


@dataclass(frozen=True, slots=True)
class _CampaignEvents:
    claims: list[_LocatedClaim] = field(default_factory=list)
    submissions: list[_LocatedSubmission] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class VerifiedEvents:
    """Verified claim and submission events through one block, grouped by campaign."""

    through_block: int
    by_campaign: dict[str, _CampaignEvents]


class CampaignReconciler:
    """Independently fetch tweets and apply protocol attribution at scoring close."""

    def __init__(
        self,
        store: ValidatorStore,
        x_provider: XProvider,
        qualification: QualificationChecker,
        *,
        short_links: ShortLinkResolver | None = None,
    ) -> None:
        self.store = store
        self._x = x_provider
        self._qualification = qualification
        self._short_links = short_links
        # Qualification at a fixed past block never changes, so those answers are kept.
        self._qualification_cache: dict[tuple[str, int], bool] = {}
        # Previews also ask at the moving chain head; only the latest head's are kept.
        self._head_qualification: tuple[int, dict[str, bool]] = (-1, {})
        self._completed_campaign_ids: frozenset[str] = frozenset()

    @property
    def completed_campaign_ids(self) -> frozenset[str]:
        """Return campaigns successfully reconciled during the latest feed cycle."""

        return self._completed_campaign_ids

    async def reconcile_feed(
        self,
        feed: CampaignFeed,
        *,
        finalized_block: int,
    ) -> list[AttributionResult]:
        """Reconcile campaigns whose scoring close is finalized, preserving unavailable ones."""

        results: list[AttributionResult] = []
        completed_campaign_ids: set[str] = set()
        self._completed_campaign_ids = frozenset()
        events: VerifiedEvents | None = None
        for campaign in sorted(feed.campaigns, key=lambda item: item.access.campaign_id):
            if campaign.settlement_block > finalized_block:
                continue
            campaign_json = campaign.model_dump_json()
            campaign_results = (
                self.store.reconciliation(
                    feed.snapshot_id,
                    campaign.access.campaign_id,
                    campaign_json,
                )
                if self.store.campaign_finalized(campaign.access.campaign_id)
                else None
            )
            if campaign_results is None:
                events = events or self.verified_events(finalized_block)
                try:
                    campaign_results = await self.reconcile_campaign(
                        campaign,
                        feed,
                        through_block=finalized_block,
                        events=events,
                        defer_unavailable_tweets=campaign.evidence_grace_ended(finalized_block),
                    )
                except ReconciliationUnavailableError as exc:
                    LOGGER.warning(
                        "final reconciliation deferred campaign=%s block=%s error=%s",
                        campaign.access.campaign_id,
                        finalized_block,
                        exc,
                    )
                    continue
            self.store.persist_reconciliation(
                snapshot_id=feed.snapshot_id,
                campaign_id=campaign.access.campaign_id,
                campaign_json=campaign_json,
                results=campaign_results,
            )
            completed_campaign_ids.add(campaign.access.campaign_id)
            results.extend(campaign_results)
        self._completed_campaign_ids = frozenset(completed_campaign_ids)
        return results

    def verified_events(self, through_block: int) -> VerifiedEvents:
        """Load verified history through one block once, grouped by campaign."""

        by_campaign: dict[str, _CampaignEvents] = defaultdict(_CampaignEvents)
        for record in self.store.verified_batches(through_block=through_block):
            reveals = {reveal.claim_id: reveal for reveal in record.batch.reveals}
            for event_index, event in enumerate(record.batch.events):
                if isinstance(event, SurplusBeneficiaryEvent):
                    continue
                located = by_campaign[event.campaign_id]
                if isinstance(event, ClaimEvent):
                    located.claims.append(
                        _LocatedClaim(
                            claim=event,
                            miner_hotkey=record.batch.miner_hotkey,
                            position=record.position,
                            timestamp=record.timestamp,
                            event_index=event_index,
                            history_start=record.history_start,
                        )
                    )
                else:
                    located.submissions.append(
                        _LocatedSubmission(
                            submission=event,
                            position=record.position,
                            timestamp=record.timestamp,
                            event_index=event_index,
                            reveal=reveals.get(event.claim_id) if event.claim_id else None,
                            history_start=record.history_start,
                        )
                    )
        return VerifiedEvents(through_block=through_block, by_campaign=dict(by_campaign))

    async def reconcile_campaign(
        self,
        campaign: CampaignRecord,
        feed: CampaignFeed,
        *,
        through_block: int | None = None,
        events: VerifiedEvents | None = None,
        defer_unavailable_tweets: bool = False,
    ) -> list[AttributionResult]:
        """Replay one campaign, optionally preserving unavailable tweets as pending.

        Callers reconciling several campaigns pass ``events`` from one
        ``verified_events`` load instead of reloading the history per campaign.
        """

        history_block = (
            campaign.access.scoring_close_block if through_block is None else through_block
        )
        if events is None:
            events = self.verified_events(history_block)
        elif events.through_block != history_block:
            raise ValueError("verified events were loaded through a different block")
        located = events.by_campaign.get(campaign.access.campaign_id, _CampaignEvents())
        claims, submissions = located.claims, located.submissions
        by_tweet: dict[str, list[_LocatedSubmission]] = defaultdict(list)
        for submission in submissions:
            by_tweet[submission.submission.tweet_id].append(submission)
        fetched: dict[str, Tweet | None] = {}
        unavailable_tweet_ids: set[str] = set()
        for tweet_id in sorted(by_tweet):
            if not any(
                item.position.block <= campaign.access.scoring_close_block
                for item in by_tweet[tweet_id]
            ):
                continue
            evidence = await self._x.fetch_tweet_by_id(tweet_id)
            if not evidence.provider_available:
                if defer_unavailable_tweets:
                    unavailable_tweet_ids.add(tweet_id)
                    LOGGER.warning(
                        "tweet evidence unavailable; deferring campaign=%s tweet_id=%s",
                        campaign.access.campaign_id,
                        tweet_id,
                    )
                    continue
                raise ReconciliationUnavailableError(f"X provider unavailable for tweet {tweet_id}")
            fetched[tweet_id] = evidence.tweet
        consumed: set[tuple[str, str]] = set()
        output: list[AttributionResult] = []

        def tweet_order(tweet_id: str) -> tuple[datetime, str]:
            value = fetched.get(tweet_id)
            return (value.created_at if value is not None else campaign.closes_at, tweet_id)

        ordered_tweets = sorted(by_tweet, key=tweet_order)
        for tweet_id in ordered_tweets:
            all_candidates = sorted(by_tweet[tweet_id], key=lambda item: item.order)
            exclusive_submission = self._exclusive_submission(campaign, all_candidates)
            candidates = [
                item
                for item in all_candidates
                if item.position.block <= campaign.access.scoring_close_block
            ]
            decision_submissions: list[SubmissionEvent | None]
            if campaign.access.exclusive_miner_hotkey is None:
                output.extend(
                    self._reject(
                        tweet_id,
                        campaign,
                        AttributionReason.LATE_SUBMISSION,
                        submission=item.submission,
                    )
                    for item in all_candidates
                    if item.position.block > campaign.access.scoring_close_block
                )
                if not candidates:
                    continue
                decision_submissions = [item.submission for item in candidates]
            else:
                decision_submissions = [exclusive_submission]
            if tweet_id in unavailable_tweet_ids:
                output.extend(
                    self._pending_evidence(tweet_id, campaign, submission=submission)
                    for submission in decision_submissions
                )
                continue
            if not candidates:
                output.extend(
                    self._reject(
                        tweet_id,
                        campaign,
                        AttributionReason.LATE_SUBMISSION,
                        submission=submission,
                    )
                    for submission in decision_submissions
                )
                continue
            tweet = fetched[tweet_id]
            if tweet is None:
                output.extend(
                    self._reject(
                        tweet_id,
                        campaign,
                        AttributionReason.TWEET_NOT_FOUND,
                        submission=submission,
                    )
                    for submission in decision_submissions
                )
                continue
            try:
                campaign_failure = self._campaign_failure(campaign, feed, tweet)
                if campaign_failure is None and campaign.required_link is not None:
                    if not await self._has_required_link(campaign.required_link, tweet):
                        campaign_failure = AttributionReason.REQUIRED_LINK_MISSING
                if campaign_failure is not None:
                    output.extend(
                        self._reject(
                            tweet_id,
                            campaign,
                            campaign_failure,
                            submission=submission,
                        )
                        for submission in decision_submissions
                    )
                    continue
                if campaign.access.exclusive_miner_hotkey is not None:
                    output.append(
                        await self._exclusive(
                            campaign,
                            tweet,
                            candidates,
                            through_block=through_block,
                        )
                    )
                    continue
                results = await self._open(
                    campaign,
                    tweet,
                    candidates,
                    claims,
                    consumed,
                    through_block=through_block,
                )
            except ReconciliationUnavailableError as exc:
                if not defer_unavailable_tweets:
                    raise
                LOGGER.warning(
                    "tweet reconciliation unavailable; deferring campaign=%s tweet_id=%s error=%s",
                    campaign.access.campaign_id,
                    tweet_id,
                    exc,
                )
                output.extend(
                    self._pending_evidence(tweet_id, campaign, submission=submission)
                    for submission in decision_submissions
                )
                continue
            output.extend(results)
            for result in results:
                if (
                    result.accepted
                    and result.miner_hotkey is not None
                    and result.claim_id is not None
                ):
                    consumed.add((result.miner_hotkey, result.claim_id))
        return output

    def _campaign_failure(
        self, campaign: CampaignRecord, feed: CampaignFeed, tweet: Tweet
    ) -> AttributionReason | None:
        if not campaign.opens_at <= tweet.created_at <= campaign.closes_at:
            return AttributionReason.POST_OUTSIDE_CAMPAIGN_WINDOW
        ecosystems = ecosystem_maps_for_campaign(feed, campaign)
        if not ecosystems:
            raise ReconciliationUnavailableError(
                f"no ecosystem map overlaps campaign {campaign.access.campaign_id}"
            )
        if tweet.author_x_id not in eligible_creator_ids_for_campaign(feed, campaign):
            return AttributionReason.CREATOR_NOT_ELIGIBLE_FOR_CAMPAIGN
        normalized = normalize_match_text(tweet.text)
        if any(normalize_match_text(term) not in normalized for term in campaign.required_terms):
            return AttributionReason.REQUIRED_TERMS_MISSING
        if tweet.text.startswith("RT @"):
            return AttributionReason.RETWEET_NOT_ALLOWED
        if tweet.in_reply_to_status_id is not None:
            return AttributionReason.REPLY_NOT_ALLOWED
        if campaign.tag is not None and campaign.tag.casefold() not in tweet.text.casefold():
            return AttributionReason.CAMPAIGN_TAG_MISSING
        if (
            campaign.quoted_tweet_id is not None
            and tweet.quoted_tweet_id != campaign.quoted_tweet_id
        ):
            return AttributionReason.REQUIRED_QUOTE_MISSING_OR_INCORRECT
        if campaign.inclusion_keywords and not any(
            keyword.casefold() in tweet.text.casefold() for keyword in campaign.inclusion_keywords
        ):
            return AttributionReason.REQUIRED_CAMPAIGN_KEYWORD_MISSING
        return None

    async def _has_required_link(self, required_link: str, tweet: Tweet) -> bool:
        """Match links written out in the post, then every ``t.co`` link X shortened.

        Every short link is looked up rather than trusting provider entities, which omit
        links beyond the first 280 characters of long posts. A short link to one of the
        post's own photos or videos is an attachment, never a link.
        """

        required = _normalize_link(required_link)
        for word in tweet.text.split():
            candidate = _SURROUNDING_PUNCTUATION.sub("", word)
            if (
                _WRITTEN_LINK.fullmatch(candidate)
                and "t.co/" not in candidate.casefold()
                and required in _link_form(candidate)
            ):
                return True
        own_media = re.compile(
            rf"https?://(?:www\.)?(?:x|twitter)\.com/{re.escape(tweet.author)}"
            rf"/status/{tweet.tweet_id}/(?:photo|video)/\d+",
            re.IGNORECASE,
        )
        for url in dict.fromkeys(match.group() for match in SHORT_LINK_TOKEN.finditer(tweet.text)):
            if self._short_links is None:
                raise ReconciliationUnavailableError("short-link resolver unavailable")
            try:
                destination = await self._short_links.resolve(url)
            except ShortLinkResolutionError as exc:
                raise ReconciliationUnavailableError(str(exc)) from exc
            if own_media.fullmatch(destination) is None and required in _link_form(destination):
                return True
        return False

    async def _exclusive(
        self,
        campaign: CampaignRecord,
        tweet: Tweet,
        submissions: list[_LocatedSubmission],
        *,
        through_block: int | None,
    ) -> AttributionResult:
        expected = campaign.access.exclusive_miner_hotkey
        candidate_seen = False
        identity_match_seen = False
        rejected_candidate: SubmissionEvent | None = None
        pending_candidate: SubmissionEvent | None = None
        for located in reversed(submissions):
            event = located.submission
            if event.miner_hotkey != expected or event.claim_id is not None:
                continue
            candidate_seen = True
            if rejected_candidate is None:
                rejected_candidate = event
            if event.creator_x_id is not None and event.creator_x_id != tweet.author_x_id:
                continue
            if (
                event.creator_x_id is None
                and located.position.block >= CREATOR_BINDING_ACTIVATION_BLOCK
            ):
                continue
            identity_match_seen = True
            if not await self._qualified(event.miner_hotkey, located.position.block):
                continue
            if not await self._qualified_at_close(event.miner_hotkey, campaign, through_block):
                if (
                    pending_candidate is None
                    and through_block is not None
                    and through_block < campaign.access.scoring_close_block
                ):
                    pending_candidate = event
                continue
            return AttributionResult(
                tweet_id=tweet.tweet_id,
                campaign_id=campaign.access.campaign_id,
                accepted=True,
                reason=AttributionReason.ACCEPTED,
                miner_hotkey=event.miner_hotkey,
                submission_id=event.submission_id,
            )
        if pending_candidate is not None:
            return AttributionResult(
                tweet_id=tweet.tweet_id,
                campaign_id=campaign.access.campaign_id,
                accepted=False,
                reason=AttributionReason.MINER_NOT_QUALIFIED,
                pending=True,
                miner_hotkey=pending_candidate.miner_hotkey,
                submission_id=pending_candidate.submission_id,
            )
        return self._reject(
            tweet.tweet_id,
            campaign,
            (
                AttributionReason.MINER_NOT_QUALIFIED
                if identity_match_seen
                else (
                    AttributionReason.AUTHOR_MISMATCH
                    if candidate_seen
                    else AttributionReason.WRONG_EXCLUSIVE_MINER
                )
            ),
            submission=rejected_candidate,
        )

    async def _open(
        self,
        campaign: CampaignRecord,
        tweet: Tweet,
        submissions: list[_LocatedSubmission],
        claims: list[_LocatedClaim],
        consumed: set[tuple[str, str]],
        *,
        through_block: int | None,
    ) -> list[AttributionResult]:
        claims_by_id = {
            (item.miner_hotkey, item.claim.claim_id, item.history_start): item for item in claims
        }
        valid_by_miner: dict[str, MatchCandidate] = {}
        submission_by_candidate: dict[tuple[str, str], SubmissionEvent] = {}
        failures: list[tuple[tuple[int, int, int, str], AttributionReason]] = []
        pending_qualification: set[tuple[int, int, int, str]] = set()
        for located in submissions:
            event = located.submission
            claim = claims_by_id.get(
                (event.miner_hotkey, event.claim_id or "", located.history_start)
            )
            if claim is None:
                failures.append((located.order, AttributionReason.CLAIM_NOT_ACTIVE))
                continue
            if (
                claim.claim.creator_x_id != tweet.author_x_id
                or (event.creator_x_id is not None and event.creator_x_id != tweet.author_x_id)
                or claim.claim.campaign_id != event.campaign_id
            ):
                failures.append((located.order, AttributionReason.AUTHOR_MISMATCH))
                continue
            if claim.timestamp >= tweet.created_at:
                failures.append((located.order, AttributionReason.CLAIM_AFTER_PUBLICATION))
                continue
            claim_identity = (claim.miner_hotkey, claim.claim.claim_id)
            if claim_identity in consumed:
                failures.append((located.order, AttributionReason.CLAIM_NOT_ACTIVE))
                continue
            active = self._active_claim_identities(claims, claim, tweet.created_at, consumed)
            if claim_identity not in active:
                failures.append((located.order, AttributionReason.CLAIM_NOT_ACTIVE))
                continue
            if (
                located.reveal is None
                or located.reveal.commitment() != claim.claim.draft_commitment
            ):
                failures.append((located.order, AttributionReason.DRAFT_REVEAL_MISMATCH))
                continue
            if not await self._qualified(claim.miner_hotkey, claim.position.block):
                failures.append((located.order, AttributionReason.MINER_NOT_QUALIFIED))
                continue
            if not await self._qualified_at_close(claim.miner_hotkey, campaign, through_block):
                failures.append((located.order, AttributionReason.MINER_NOT_QUALIFIED))
                if (
                    through_block is not None
                    and through_block < campaign.access.scoring_close_block
                ):
                    pending_qualification.add(located.order)
                continue
            candidate = MatchCandidate(
                miner_hotkey=claim.miner_hotkey,
                claim_id=claim.claim.claim_id,
                draft=located.reveal.draft,
            )
            valid_by_miner[claim.miner_hotkey] = candidate
            submission_by_candidate[(candidate.miner_hotkey, candidate.claim_id)] = event
        submissions_by_order = {item.order: item.submission for item in submissions}
        results = [
            self._reject(
                tweet.tweet_id,
                campaign,
                reason,
                submission=submissions_by_order[order],
                pending=order in pending_qualification,
            )
            for order, reason in failures
        ]
        if not valid_by_miner:
            return results
        decision = choose_match(
            tweet.text,
            list(valid_by_miner.values()),
            public_text=_public_match_text(campaign),
        )
        winner_submission = (
            submission_by_candidate[(decision.winner.miner_hotkey, decision.winner.claim_id)]
            if decision.winner is not None
            else None
        )
        failed_orders = {order for order, _ in failures}
        for located in submissions:
            if located.order in failed_orders:
                continue
            event = located.submission
            latest = valid_by_miner[event.miner_hotkey]
            selected = submission_by_candidate[(latest.miner_hotkey, latest.claim_id)]
            accepted = event is winner_submission
            result = AttributionResult(
                tweet_id=tweet.tweet_id,
                campaign_id=campaign.access.campaign_id,
                accepted=accepted,
                reason=(
                    AttributionReason.ACCEPTED
                    if accepted
                    else AttributionReason.DUPLICATE_TWEET
                    if decision.winner is not None or event is not selected
                    else AttributionReason(decision.reason)
                ),
                miner_hotkey=event.miner_hotkey,
                submission_id=event.submission_id,
                claim_id=event.claim_id,
                winner_score=decision.winner_score,
                runner_up_score=decision.runner_up_score,
            )
            if accepted:
                results.insert(0, result)
            else:
                results.append(result)
        return results

    @staticmethod
    def _active_claim_identities(
        claims: list[_LocatedClaim],
        target: _LocatedClaim,
        published_at: datetime,
        consumed: set[tuple[str, str]],
    ) -> set[tuple[str, str]]:
        active = sorted(
            (
                item
                for item in claims
                if item.miner_hotkey == target.miner_hotkey
                and item.claim.campaign_id == target.claim.campaign_id
                and item.claim.creator_x_id == target.claim.creator_x_id
                and item.history_start == target.history_start
                and item.timestamp < published_at
                and (item.miner_hotkey, item.claim.claim_id) not in consumed
            ),
            key=lambda item: item.order,
        )
        return {(item.miner_hotkey, item.claim.claim_id) for item in active[-MAX_ACTIVE_CLAIMS:]}

    async def _qualified(self, hotkey: str, block: int) -> bool:
        key = (hotkey, block)
        if key not in self._qualification_cache:
            self._qualification_cache[key] = await self._qualification.eligible(hotkey, block)
        return self._qualification_cache[key]

    async def _qualified_at_close(
        self, hotkey: str, campaign: CampaignRecord, through_block: int | None
    ) -> bool:
        """Check qualification at scoring close, or at the chain head before it."""

        close = campaign.access.scoring_close_block
        if not through_block or through_block >= close:
            return await self._qualified(hotkey, close)
        head, answers = self._head_qualification
        if head != through_block:
            answers = {}
            self._head_qualification = (through_block, answers)
        if hotkey not in answers:
            answers[hotkey] = await self._qualification.eligible(hotkey, through_block)
        return answers[hotkey]

    @staticmethod
    def _exclusive_submission(
        campaign: CampaignRecord,
        submissions: list[_LocatedSubmission],
    ) -> SubmissionEvent | None:
        expected = campaign.access.exclusive_miner_hotkey
        if expected is None:
            return None
        return next(
            (
                located.submission
                for located in reversed(submissions)
                if located.submission.miner_hotkey == expected
                and located.submission.claim_id is None
            ),
            None,
        )

    @staticmethod
    def _reject(
        tweet_id: str,
        campaign: CampaignRecord,
        reason: AttributionReason,
        *,
        submission: SubmissionEvent | None = None,
        pending: bool = False,
    ) -> AttributionResult:
        return AttributionResult(
            tweet_id=tweet_id,
            campaign_id=campaign.access.campaign_id,
            accepted=False,
            reason=reason,
            pending=pending,
            miner_hotkey=submission.miner_hotkey if submission is not None else None,
            submission_id=submission.submission_id if submission is not None else None,
            claim_id=submission.claim_id if submission is not None else None,
        )

    @staticmethod
    def _pending_evidence(
        tweet_id: str,
        campaign: CampaignRecord,
        *,
        submission: SubmissionEvent | None = None,
    ) -> AttributionResult:
        """Keep unavailable evidence explicit without turning it into rejection."""

        return AttributionResult(
            tweet_id=tweet_id,
            campaign_id=campaign.access.campaign_id,
            accepted=False,
            reason=AttributionReason.EVIDENCE_UNAVAILABLE,
            pending=True,
            miner_hotkey=submission.miner_hotkey if submission is not None else None,
            submission_id=submission.submission_id if submission is not None else None,
            claim_id=submission.claim_id if submission is not None else None,
        )
