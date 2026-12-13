# Bitcast X v3 protocol

This document is the self-contained protocol overview for the Bitcast X miner and validator in
this repository. It covers SN93 mechanism 1, the `preclaim_v2` mining path, scoring, and
floor-first weight construction. No external source repository is
required to understand or implement the released behavior.

The exact schemas and formulas shipped by a release are authoritative. Their primary source files
are linked below, and the golden-vector and deterministic replay tests pin behavior. A release must
update this document and the [compatibility policy](protocol-compatibility.md) when it changes a
consensus-visible rule.

## Roles and trust boundaries

- A **campaign publisher** publishes the current campaign manifest and immutable,
  digest-addressed ecosystem maps. These define campaign timing, creator eligibility, content
  requirements, attribution mode, and reward inputs.
- A **miner** is an SN93 hotkey that commits creator claims and submissions on chain, advertises an
  HTTP endpoint through its metagraph axon record, and serves the complete committed batches.
- A **validator** discovers miners from finalized metagraph state, authenticates batch requests,
  verifies every batch against historical chain state, independently obtains public X evidence,
  recalculates provisional campaign results, freezes positive reward allocations, and calculates
  mechanism-1 weights.
- X-data and LLM providers are availability and evidence dependencies. Their failure does not
  become a rejection. Settlement waits up to 900 blocks (three hours) for evidence a provider could
  not return; after that, a tweet whose post cannot be fetched remains explicitly pending while
  independently verifiable campaign tweets continue through final scoring and rewards, and a
  fetched tweet with an incomplete engagement lookup is scored with the engagers that were found.

- The TAO/USD price is an external input to weights. Alpha's TAO price and the miner emission are
  read from finalized chain state. When the TAO/USD price is unavailable, weights fall back to floor
  proportions rather than failing the cycle.

The campaign publisher, X provider, configured LLM, and TAO/USD price source are not decentralized
by this protocol.
Validators independently verify miner history and repeat the scoring rules, but they consume the
same published campaign input and external public-content evidence.

## Version map

Several version numbers cover different boundaries and must not be conflated:

| Boundary | Current version | Meaning |
| --- | --- | --- |
| Campaign manifest | `6` | Adds optional `client_whitelist`; `max_members` becomes optional only with a whitelist |
| Validator-to-miner HTTP | `3` | `/v3/batches` includes each batch's claimed finalized chain position |
| Temporary HTTP overlap | `2` | `/v2/batches` returns the same complete batches without positions |
| Claim event | `2` | Strict claim schema and draft-commitment hashing |
| Batch content and envelope | `2` or `3` | Version 3 identifies a post-recovery history; version 2 is historical replay |
| Submission event | `2` or `3` | Version 3 adds the immutable creator X ID; version 2 is historical replay only |
| Surplus-beneficiary event | `1` | Names the hotkey that receives a miner's surplus weight |
| Campaign mining mode | `preclaim_v2` | Uses committed claims and submissions; legacy campaigns are retired |

The strict wire models are in
[`src/bitcast_x/protocol/models.py`](../src/bitcast_x/protocol/models.py), canonical encoding is in
[`src/bitcast_x/protocol/canonical.py`](../src/bitcast_x/protocol/canonical.py), and the fixed
commitment envelope is in
[`src/bitcast_x/protocol/commitments.py`](../src/bitcast_x/protocol/commitments.py).

## Public campaign input

The configured campaign URL returns a v6 manifest. Each map reference includes its ecosystem ID,
activation time, byte size, path, and `sha256-<hex>` digest. Miners may list campaigns without
downloading maps. Validators download the maps needed for scoring, enforce the response-size bound,
and verify each digest before caching. After a complete map is verified, validators durably bind its
`(ecosystem_id, run_id)` identity to the first accepted digest and reject a later manifest that
changes that binding. Rank eligibility unions the qualifying creators from every map whose active
interval overlaps the campaign. For scoring, validators still select the map active when the tweet
was published as the tweet-time influence input.

Each campaign configures:

- `campaign_id`, `mechanism_id`, and `mining_protocol`;
- the UTC open/close interval and finalized `scoring_close_block`;
- an optional `exclusive_miner_hotkey`;
- eligible ecosystem pools, their historical maps, and a positive `max_members` cutoff, which may
  be omitted only when the campaign has a `client_whitelist`;
- brief text, required terms, language, tag, quoted-tweet, keyword, and prompt-version rules;
- reward pool, optional per-creator tweet limit, and emission block interval.

`client_whitelist` is an optional list of unique numeric X user IDs chosen by the client running
the campaign. Missing/null leaves pool-rank eligibility unchanged. With a `max_members` cutoff, a
creator must be on the whitelist and pass the rank rule above; without one, being on the whitelist
is sufficient and the campaign's pools only supply scoring influence. An eligible author absent
from the scoring map receives the map's minimum considered influence, as before. The list is
public. A creator outside it fails with `creator_not_eligible_for_campaign`.

`required_link` is an optional nullable string of 1–255 characters without whitespace. When set,
an expanded post-link destination must contain it after both strings are casefolded, stripped of
a leading `http:` or `https:`, and stripped of a `www.` that follows any leading slashes (so
destinations compare as `//host/path`). `https://www.a.io/x`, `/www.a.io/x` and `a.io/x` are
equivalent requirements; a path-only requirement such as `/x/c` keeps its slash. Paths and query
strings participate in this loose substring match. Missing/null leaves existing behavior unchanged.
A post's links are the links written out in its text (a word starting with `http://`,
`https://` or `www.`, or a bare domain such as `a.io/x`; X does not always shorten them) and the
destination of every `https://t.co/` short link in its full text, each looked up with one HEAD
request without following redirects and cached. Provider URL entities are not used: they omit
links beyond the first 280 characters of long posts. A short link to the post's own photo or video
(`x.com/<author>/status/<id>/photo|video/<n>`) is an attachment and never satisfies the
requirement. An unavailable lookup follows the same evidence grace/pending rules below. This
applies to open and exclusive campaigns, and `required_link` is public text for draft matching.

Campaign and map schemas reject unknown fields, ambiguous duplicate IDs, naive timestamps, invalid
windows, and incomplete emission bounds. The `campaign_id` is the stable identity. Until a positive
reward allocation exists, validators adopt the latest complete record published for that ID,
including routing and content-rule corrections. Attribution, scores, empty economics, and a
successful zero-value publication are provisional: validators replace them on the next cycle and
publish replaceable status updates for miner visibility. Once at least one positive per-tweet daily
USD floor exists, the contract and its complete result become immutable.

`prompt_version` explicitly selects one of four semantic-evaluation templates. Version 1 retains
the original sponsor-oriented evaluation used by existing campaigns. Version 2 evaluates
conventional sponsored coverage. Version 5 evaluates honest product or service reviews: positive,
neutral, mixed, critical, and negative conclusions are equally valid; the post must instead make
the product or service its primary subject, contain a specific assessment with supporting
substance, and meet the brief's objective coverage requirements. Sentiment, ratings, and
conclusions prescribed by a version-5 brief are not eligibility requirements. Version 6 is the
generic compliance prompt that checks only whether the post follows every instruction in the
brief, without adding product-, brand-, review-, or sentiment-specific rules. Every available
template is byte-stable and pinned by a golden SHA-256 test.

The schema and digest checks are implemented in
[`src/bitcast_x/campaigns.py`](../src/bitcast_x/campaigns.py).

## Miner claim and submission flow

For an open `preclaim_v2` campaign:

1. The platform creates a random 128-bit `claim_id` and 256-bit nonce. The private draft is NFKC
   normalized and committed as
   `SHA-256("dx2/draft" + NUL + canonical_json({claim_id, draft_nfkc, nonce}))`.
2. The miner queues a public `ClaimEvent` containing the campaign, immutable numeric creator X ID,
   UTC creation time, and draft commitment. The draft and nonce remain private at this stage.
3. The miner includes the claim in its next hash-linked batch and commits the batch envelope through
   Bittensor's Commitments pallet. The platform reports `safe_to_post` only after finalization and
   an exact read-back of the stored bytes.
4. After the creator publishes, the platform queues a `SubmissionEvent` containing the campaign,
   numeric tweet ID, miner hotkey, signed creator X ID, and `claim_id`. The corresponding draft
   reveal is served with the completed batch so validators can recompute the earlier commitment.
5. The submission must be committed no later than `scoring_close_block`.

At most five unconsumed claims are active for each `(miner hotkey, campaign, creator X ID)`. Claims
are ordered by finalized block, extrinsic index, and event index; a sixth claim evicts the oldest.
An accepted claim is consumed and cannot win another tweet.

An exclusive campaign skips claims and lexical matching. Its submission uses a null `claim_id` and
is accepted only from the campaign's fixed exclusive miner hotkey when the committed creator X ID
equals the independently fetched tweet author, after the normal tweet, qualification, and timing
checks. A version-2 direct submission committed before block `8,920,000` remains governed by the
legacy rule so already committed campaign work is not retroactively invalidated. At and after that
activation block, direct submissions must be version 3 and the creator binding must match. A
creator ID present on any submission must always match the independently fetched author.

The reference platform API exposes these operations behind bearer authentication at
`/api/v1/claims`, `/api/v1/submissions`, `/api/v1/campaigns`, and
`/api/v1/qualification`. The API is an
operator convenience; the committed events and batches are the protocol record.

## Batches, chain anchors, and validator transport

Events are durably queued and placed into append-only batches. Within one history, sequence 1 has
no previous hash and every later batch includes the prior batch hash. Batch content is canonical
UTF-8 JSON with sorted keys, NFKC strings, UTC timestamps, explicit nulls, and no non-finite
numbers. Legacy batch digests use the domain `dx2/batch`.

The on-chain envelope is exactly 45 bytes:

```text
"DX2" | sequence:u64 big-endian | event_count:u16 big-endian | batch_hash:32 bytes
```

### Future-only history recovery

Losing a miner's local batch database does not authorize rewriting the batches validators already
accepted. It also does not permanently exclude the signing hotkey. After explicitly confirming
the abandoned hotkey, the miner generates a random history ID. The first batch in that history is
version 3, starts at sequence 1 with no previous hash, and uses the domain `dx3/batch`. Its on-chain
pointer carries the same history ID and is the atomic recovery boundary:

```text
"DX3" | history_id:32 bytes | sequence:u64 big-endian |
        event_count:u16 big-endian | batch_hash:32 bytes
```

Later batches retain the same history ID and continue the ordinary sequence and hash chain. No
operator supplies or looks up a sequence number; sequence is local to the signed history.

Validators independently read the first batch's historical position and require the signed bytes,
hotkey, new never-before-used history ID, first sequence, and ordering to match before advancing.
Their cursor is
`(history_id, sequence, batch_hash)`, so the same sequence can safely exist in different histories.
They retain all earlier batches and settled results and never return to a closed history. Claims
do not cross the boundary: a
post-resume submission may use only a post-resume claim, so abandoned private state cannot be
recreated or replayed. A resume may therefore discard pending participation, but cannot create
evidence before its first batch, change accepted evidence, or reset settled economics.

The miner serves complete finalized batches through `POST /v3/batches`. Requests use Bittensor v11
HTTP authentication bound to the miner receiver hotkey, request method, path, body, timestamp, and
nonce. Replayed requests and callers without a current validator permit are rejected. Request,
response, page-count, and per-validator rate bounds apply.
Both batch routes incrementally enforce the request byte limit even without Content-Length,
and enforce `BITCAST_X_REQUEST_TIMEOUT_SECONDS` while reading. Signature verification still
requires the bounded complete body. Signed callers consume their rate allowance before permit
authorization. Permit snapshots are shared across hotkeys for up to 12 seconds; failed refreshes
fail closed rather than serving stale permits.

Discovery accepts only literal globally routable IP addresses and valid nonzero TCP ports.
Private/local addresses and hostnames are not production miner endpoints. No fixed port
allowlist is imposed: independent miner operators may advertise any valid TCP port.

The v3 response includes the miner-reported `(block, extrinsic_index)` for each batch. A validator
does not trust that position: it reads the historical finalized block, verifies the exact signed
Commitments extrinsic and stored envelope, then verifies the batch sequence, previous hash, event
count, and batch hash. It finally compares the reconstructed tip with the miner's latest on-chain
envelope. Only then does its durable per-miner cursor advance.

An unavailable endpoint retains its cursor for a later retry. A signature, sequence, hash,
position, or manifest conflict quarantines that miner's current reconciliation without changing
other miners' verified history.

The implementation is in [`src/bitcast_x/miner/engine.py`](../src/bitcast_x/miner/engine.py),
[`src/bitcast_x/transport.py`](../src/bitcast_x/transport.py), and
[`src/bitcast_x/validator/ingestion.py`](../src/bitcast_x/validator/ingestion.py).

## Qualification and attribution

Qualification is evaluated from finalized historical chain state. A versioned qualification entry
contains an owner hotkey, minimum conviction in alpha, an optional minimum miner-hotkey stake in
alpha, and an effective block. The complete Finney netuid 93 history is release-pinned in the
shared miner and validator package rather than independently configured by operators. A miner
qualifies through either enabled path:

- its controlling coldkey's lock targets the configured owner hotkey with at least the required
  conviction; or
- its miner hotkey has at least the required alpha staked to it on the campaign subnet, aggregated
  across all source coldkeys.

The source coldkey does not affect the miner-hotkey stake path. A missing or zero threshold disables
only its corresponding path; when both paths are disabled, qualification is explicitly disabled.
Existing schedule entries without `minimum_self_stake_alpha` therefore remain lock-only. The
explanatory qualification endpoint retains the compatibility field names `self_stake_alpha`,
`required_self_stake_alpha`, and `qualified_via`; `self_stake_alpha` reports the aggregate stake on
the miner hotkey for the subnet. The final attribution check uses the rule effective at the
campaign's scoring close; pre-close results may remain pending while the miner can still qualify.

Before attribution, the validator independently fetches the tweet and requires:

- publication within the inclusive campaign UTC window;
- an author X ID ranked within the campaign's top `max_members` in at least one configured
  ecosystem map whose active interval overlaps the campaign;
- all required terms and any configured tag or quoted tweet;
- at least one configured inclusion keyword, when present;
- the configured language, except unknown/undetermined provider values;
- an original tweet rather than a retweet or reply.

For an open campaign, the referenced claim must belong to the submitting miner, campaign, and tweet
author; precede publication; remain in the five-claim active set; remain unconsumed; and have an
exact reveal. The latest valid candidate from each miner competes in the matcher.

Matcher text is NFKC-normalized, case-folded, URL-normalized, and whitespace-normalized. The score
is:

```text
0.55 * character-trigram Dice(draft, tweet)
+ 0.45 * multiset-token Jaccard(draft, tweet, public campaign terms removed)
```

A winner needs a score of at least `0.70` and a margin of at least `0.10` over the runner-up. An
exact tie, weak match, or narrow margin abstains rather than assigning the tweet.

Every open-campaign submission receives its own accepted, pending, or rejected result for the
current campaign cycle, carrying its `miner_hotkey`, `submission_id`, and referenced `claim_id`.
Invalid candidates retain their own failure reason, including pending qualification before close.
Only the latest valid submission per miner competes; superseded valid submissions and valid
submissions that lose to a winner receive `duplicate_tweet`. When the matcher abstains, each
competing submission receives its reason and scores. At most one submission per tweet is accepted.
Attribution summary counts count submissions; scored tweet counts and rewards still count only
the accepted tweet. Exclusive campaigns retain their single result per tweet.
Final reconciliation waits for unavailable evidence until 900 blocks after the campaign's
settlement block (its emission start, or its scoring close when it has none), so a temporary outage
cannot make validators freeze different results. Evidence still unavailable after that remains
`evidence_unavailable` pending rather than rejecting the tweet or blocking independently verifiable
campaign results. A campaign with no
positive allocation is retried, so later evidence or an updated brief can replace that provisional
decision. Campaign checks report the first failed requirement
in deterministic evaluation order: `post_outside_campaign_window`,
`creator_not_eligible_for_campaign`, `required_terms_missing`, `retweet_not_allowed`,
`reply_not_allowed`, `campaign_tag_missing`, `required_quote_missing_or_incorrect`,
`required_campaign_keyword_missing`, or `required_link_missing`. The broader `campaign_ineligible` reason remains valid for
aggregate campaign limits and incompatible campaign routing. The complete reason enum and
model are in [`src/bitcast_x/protocol/models.py`](../src/bitcast_x/protocol/models.py); the replay
rules are in
[`src/bitcast_x/validator/reconciliation.py`](../src/bitcast_x/validator/reconciliation.py), and
the matcher is in [`src/bitcast_x/matcher.py`](../src/bitcast_x/matcher.py).

Rank is deterministic: accounts are ordered by influence descending and immutable numeric X ID
ascending for ties. Being present elsewhere in the full ecosystem map is not campaign eligibility,
and prior participation does not bypass the cutoff for a later tweet. Positive results settled
before the v4 cutoff was published remain immutable rather than being recalculated retroactively;
zero-value campaigns adopt the current cutoff when retried.

## Scoring and rewards

Only accepted attributions that pass the campaign's semantic brief evaluation enter rewards.
Engagement evidence is taken from the configured X provider and retained provisionally until the
campaign produces a positive allocation. The validator sends one JEV request per tweet to
OpenRouter's `/api/v1/systemone` endpoint, using the pinned `typesafe/jev-1.13` model and the
existing `BITCAST_X_OPENROUTER_API_KEY`. The request carries the brief, the selected version's rules,
a final verdict, a product-identity check and that version's yes/no rule gates. The validator also
checks in code that every tag or link the brief explicitly requires is present. The tweet passes
only when every check passes. Final scoring waits out the same 900-block grace period. After it,
a tweet whose post is available but whose engagement lookup (retweeters or quote search) is still
incomplete is scored from its baseline and the engagers that were fetched, because the baseline is
nearly all of a score. Semantic evidence still unavailable leaves only that tweet's reward
disposition pending, and available tweets continue without translating the outage into rejection.
Previews score the same way.
Request text and decision thresholds are shipped in this repository. A new prompt version is dormant
until selected by a campaign; changing an existing version would change its durable cache key and
evaluation behavior.

The published `reasoning` explains failed checks in plain language for creators. It does not
include internal check names or model scores. An overall rejection without a more specific result
states that no specific unmet requirement was identified. These messages describe the scored
conditions, not a model-written explanation. Numeric results remain in the validator's durable
`detailed_breakdown` for audit; wording does not change pass/fail decisions.

The engagement score starts at twice the author's influence. Retweets from considered accounts add
`1 * influence`; quotes add `3 * influence`. Quotes come from a quote search, which is skipped when
the post itself reports a quote count of zero. When a positive relationship score exists from an
engager to the author, that contribution is multiplied by `0.1 + 0.9 / relationship_score`.
Self-engagement is excluded. After brief evaluation, passing campaign participants cannot increase
one another's scores. Influence uses the maximum of the tweet-time value, current considered value,
and the current map minimum; an account dropped from the latest map retains half its prior value.
Scores are rounded to six decimal places.

### Immutable X-ID scoring activation

Each campaign independently selects its scoring identity from its UTC `opens_at`:
`opens_at >= 2026-11-16T00:00:00Z` uses immutable numeric X IDs; an earlier opening uses
the historical username-matching rules, even when scored or replayed after that date.
This is not a wall-clock switch, a close-time switch, or an operator setting. The campaign
contract retained with settled economics supplies the same boundary on restart.

For ID campaigns, author influence, considered membership, relationship edges, self-engagement
exclusion, participant exclusion, engagement deduplication, and featured-author/engager bonuses
match X IDs, not current or historical handles. Display usernames remain labels; a reused handle
does not transfer another account's influence or relationship. Influence and reward formulas
remain unchanged. Pre-cutover campaigns retain their legacy matching and formulas.

Provider engagement evidence uses `EngagementIdentity(x_id, username, kind)` through
`fetch_engagements_by_id`. Its `engagements-x-id` cache namespace never reads legacy
username-only engagement entries. Missing immutable identity must not be reconstructed by
matching a display username.

This coordinated validator scoring release changes no miner-validator wire version, campaign
manifest version, claim/submission schema, canonical hash, or commitment envelope. No miner
upgrade is needed for this scoring cutover. Brief-tweet uploads add `author_x_id` beside the
existing display `author`, including previews; this is an additive application payload field,
not a miner transport change.

Positive allocations and their stored scores remain frozen, rather than being rescored under
the new identity rule. Historical raw-input recomputation must still choose the campaign's
original rule and retain its original evidence and map versions. The live legacy scorer can
be retired only after the last pre-cutover campaign is finalized, and only if historical
replay remains available through retained versioned code and inputs; the calendar boundary
alone is not permission to delete it.


Reward construction then:

1. divides each campaign reward pool into seven equal daily budgets;
2. greedily assigns a tweet to at most one campaign by its estimated payout, enforcing any
   per-creator campaign limit;
3. applies four relative performance bonuses—views, views per follower, total engagements, and
   engagements per view—each adding at most 5% to score;
4. at the first healthy preview on or after one day before the campaign's UTC `closes_at`,
   deterministically selects one of the five most-viewed campaign-local assigned tweets whose
   engagement rate, `(likes + reposts + replies + quotes) / views`, is at least 0.5% and, from
   500 views, at most 8%, and pins that featured identity; a campaign with no such tweet has no
   featured tweet. Final rewards apply a 1.05 score multiplier to the featured tweet's author and
   engaging accounts when it still qualifies;
5. divides the daily budget in proportion to `max(score, 0) ** 0.65` and freezes the per-tweet
   daily USD floors;
6. builds the mechanism-1 weight vector floor-first, as described below.

### Floor-first weights

Each accepted tweet's frozen daily USD **floor** is what its miner owes the creator for each day of
the campaign's seven-day emission window. A **miner's floor** is the sum over its tweets in campaigns
whose emission window contains the weight block, counting each `(campaign, tweet)` once. Weights
pay every miner 115% of its floors in USD, then give everything left to the top miner:

```text
V = daily miner emission (alpha) x alpha price (USD)       # emission value
F = sum of miner floors (USD per day)
P = 1.15 x F                                               # paid floors
funding ratio = min(1, V / P)

weight_i       = 1.15 x floor_i / V        when V > P, plus 1 - P / V for the top miner
weight_i       = floor_i / F               when V <= P (a shortfall)
floor weight_i = min(weight_i, floor_i / V)                # up to 100% of floor_i
surplus_i      = weight_i - floor weight_i                 # everything beyond 100% of floor_i
```

The **top miner** is the one with the largest floors; the lowest UID wins a tie. Because every
miner's floors are scaled by the same 115%, it is also the miner that earns the most from its
floors, and it alone receives the remainder: the emission value left after the paid floors. Every
other miner receives 115% of its floors. When `V <= P` (a **shortfall**) floors are paid pro rata
and there is no remainder. A miner's **surplus** is everything it is paid beyond 100% of its
floors: its 15% bonus, plus the remainder for the top miner, or its pro rata share above its floors
in a shortfall where `V > F`.

The **pricing snapshot** for a weight block has three inputs. The daily miner emission is
`7200 x alpha_out_emission x miner share x` the mechanism's share of the emission split, where the
miner share is the miner slot of the subnet's `SubnetEmissionWeights` (u64 parts of one). The owner
sets that split, so burn, recycle and gamma shares to other subnets reduce it; SN93 has paid 40.70%
to miners since block 9,607,465. Alpha's TAO price is the chain's moving average,
`SubnetMovingPrice` (about an eight-hour half-life for SN93), not the pool's spot
`tao_in / alpha_in`, so one block's trading cannot move it. All are read from
finalized state at that block. TAO/USD comes from CoinGecko; a failed request reuses the last quote,
read back from the validator's stored allocations after a restart, for up to 7,200 blocks (a day).
A snapshot is fixed once per block. When no snapshot is available, all weight is
split in floor proportions. That still covers paid floors whenever they are funded but spreads the
top miner's remainder across all miners, and no surplus is measured or donated that cycle.

### Surplus beneficiary

A miner may commit a `surplus_beneficiary` event in its ordinary batch history:

```json
{"version": 1, "kind": "surplus_beneficiary", "event_id": "<128-bit hex>",
 "beneficiary_hotkey": "<ss58 hotkey or null>"}
```

The batch's miner hotkey is the donor. The latest designation in chain order (block, extrinsic,
event index) stays in force until replaced, and a null `beneficiary_hotkey` clears it. Validators
that predate this event quarantine a batch carrying it, so every validator must upgrade before a
miner emits one.

At weight time a donor keeps its floor weight and gives its surplus weight to the beneficiary's UID.
The beneficiary may be any registered hotkey, including the burn UID. Each donation moves only the
donor's own surplus, computed before any donation, so chains and cycles never pass weight on twice.
An unregistered beneficiary, a self-designation, a shortfall with `V <= F` or an unpriced cycle
donates nothing.
The reference miner commits the hotkey configured in `BITCAST_X_MINER_SURPLUS_BENEFICIARY` once it
differs from the miner's latest designation; unsetting it commits a clearing event.

If no `preclaim_v2` miner has productive content, its standalone fallback assigns the vector to
burn UID 0. The formulas are in [`src/bitcast_x/scoring.py`](../src/bitcast_x/scoring.py) and
[`src/bitcast_x/rewards.py`](../src/bitcast_x/rewards.py). Positive attribution, evidence, reward
decisions, and weights are durable and reused after restart. Zero-value state is also durable for
inspection and crash recovery, but it is replaced by the next successful campaign cycle.
The featured identity is creator-visible once pinned and is never replaced by a different tweet.
The pin does not freeze the campaign contract: edits are adopted until economics settle, as for any
campaign. At settlement the pinned tweet receives the featured bonus if it still qualifies;
otherwise that campaign settles without a featured bonus. If no pin exists, for example after
downtime, the final reward cycle selects the featured tweet from final data. Either way the
featured identity freezes with the campaign's rewards.

## Legacy campaign retirement

The last `legacy_connection` campaign completed emissions on 2026-09-01. The validator no longer
collects legacy tweets, replays legacy snapshots, emits legacy referrals, or combines legacy
weights with preclaim rewards. All weight construction uses the preclaim reward vector, including
its normal burn behavior. `legacy_connection` is no longer a valid `mining_protocol`: a feed that
carries it fails validation and the cycle fails closed. A stored contract that still names it is
quarantined if it is ever read, without affecting other campaigns.

Historical records retain their original protocol identifiers. Existing signed preclaim histories,
creator-binding activation rules, and batch wire compatibility remain in force. Preserve archived
legacy state for audit and rollback; historical payment obligations are handled outside this
validator. See the [operator runbook](operator-runbook.md).

## External data and operator-visible effects

- On chain: the miner endpoint record, 45-byte batch tip envelopes, and validator weight
  submissions when explicitly enabled.
- Miner-to-validator: complete claims, submissions, and post-publication draft reveals over signed
  HTTP. The draft is private only until its submission is batched.
- Campaign service: manifest and ecosystem-map requests.
- X provider: public tweet and engagement lookup identifiers and campaign discovery queries.
- OpenRouter / TypeSafe JEV: public tweet text and campaign brief content; no wallet secret or
  private draft is required for semantic scoring.
- CoinGecko: one TAO/USD price request per validator weight cycle; nothing is sent beyond the
  request.
- Central ingestion, when explicitly enabled: hotkey-signed frozen campaign, attribution, scoring,
  and reward output.
- Remote logging, when configured: application log records. Operators must treat logs as potentially
  sensitive and configure or disable the sink according to their policy.

Wallet secret material remains local to the miner or validator process and is never part of a
protocol event, batch response, campaign feed, LLM prompt, or ingestion payload.

## Compatibility and verification

The [compatibility policy](protocol-compatibility.md) defines when a protocol version must change,
how overlap works, and when an older version may be removed. The
[operator runbook](operator-runbook.md) defines durable state, backup, upgrade, rollback, health,
and incident handling.

Behavior is pinned by the protocol, commitment, transport, reconciliation, scoring, rewards,
qualification, campaign, and restart tests under [`tests/`](../tests/). Run the complete release
gate with:

```bash
uv sync --locked --all-extras
uv run ruff format --check .
uv run ruff check .
uv run mypy
uv run pytest
```
