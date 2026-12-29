# Changelog

All notable changes to Bitcast X are recorded here. This project follows
[Semantic Versioning](https://semver.org/); software release versions are separate from the wire,
campaign-manifest, and event-schema versions documented in `docs/protocol.md`.

## [3.1.0] - Unreleased

### Paced Desearch quote searches

- Space quote searches evenly at `BITCAST_X_DESEARCH_SEARCHES_PER_MINUTE` (default 3) and ask a
  refused search (HTTP 429) again after the wait Desearch gives. After eight failures in a row
  searches pause for five minutes, so an outage does not hold up weights. Settlement used to retry
  every quoted post in bursts, ignoring that wait; when Desearch ran short of capacity on 2026-12-28
  a campaign was refused for three hours and settled without some engagers. Scoring and reward rules
  are unchanged.

### Open-campaign submission results

- Return every open-campaign submission's identity with its rejection or pending result, so
  miner applications can display failures and creators can submit a corrected tweet. Invalid
  candidates retain their own reason; superseded candidates and match losers report
  `duplicate_tweet`. Only the winner receives the tweet's reward status. Accepted attribution,
  scoring and reward amounts are unchanged.
- The miner API accepts a corrected tweet for a consumed claim once validators have rejected the
  attribution of every tweet submitted for it; a provisional rejection while the campaign is open
  is enough. Validators consume a claim only by accepting an attribution, so the correction can
  still win; a tweet that only failed its brief check still consumed the claim. The claim is never
  reported safe to post again for a new draft.

### Featured tweet engagement band

- The featured tweet is drawn only from assigned tweets whose engagement rate,
  `(likes + reposts + replies + quotes) / views`, is at least 0.5% and, from 500 views, at most
  8%. Tweets with views far above their interactions, or with padded likes and replies, no longer
  win the 5% featured bonus; a campaign with no tweet in the band has no featured tweet. Excluded
  tweets are logged as `event=featured_tweets_excluded` with their views and rate. Existing pins
  are unchanged. Upgrade every validator together so they draw from the same pool.

### Client whitelists

- Read campaign manifest v6, which adds optional `client_whitelist`: numeric X IDs chosen by the
  client running the campaign. With `max_members` a creator must be whitelisted and within the
  pool rank cutoff; without it the whitelist alone decides eligibility and pools only supply
  scoring influence. Explicit retired v3/v4/v5 URLs map to v6; the publisher keeps v4/v5 unchanged
  and omits whitelist campaigns from them. Unset whitelists are omitted from serialized contracts,
  so existing state stays byte-identical; validator SQLite schema is unchanged. Deploy validators
  before setting the field on briefs.

### Required campaign links

- Read campaign manifest v5, retaining the required `max_members` cutoff and automatically
  migrating explicitly configured v3/v4 URLs. The publisher retains unchanged v4 for older clients.
- Enforce optional `required_link` against the links written out in a post and the destination
  of every `t.co` short link in its full text, including exclusive campaigns and long posts whose
  provider entities omit later links. Each short link is looked up once with a no-follow HEAD into
  a bounded persistent `short-links.json` cache shared by preview and final reconciliation; the
  post's own photos and videos never count. Unavailable lookups defer through evidence grace, then
  remain pending; confirmed misses report `required_link_missing`.
- Omit unset link requirements from serialized contracts so existing campaign state remains
  byte-identical; validator SQLite schema stays unchanged. Deploy validators before setting the
  field on briefs. Rollback is safe for unchanged campaigns, not newly stored link-required ones.

### Security

- Bound streamed `/v2/batches` and `/v3/batches` bodies before authentication, with a read
  deadline. Rate-limit signed callers before permit checks; share a fail-closed 12-second
  metagraph snapshot so rotating unregistered hotkeys cannot amplify chain RPC traffic.
- Discover only literal globally routable miner IPs with valid ports, rejecting private,
  loopback, link-local, multicast, hostname, and malformed axon destinations.

### Added

- Validator-only immutable X-ID scoring for campaigns opening at or after
  `2026-11-16T00:00:00Z`, including influence, relationships, exclusions and featured bonuses.
  Earlier campaigns retain historical username matching regardless of evaluation time.
  ID engagement evidence has a separate cache namespace; frozen positive economics are preserved.
  Pre-cutover serialized scores omit the new identity flag so previous validators can reload them.
  No miner upgrade or miner-validator wire/schema/hash change is required.
- Add `author_x_id` alongside the display `author` in preview and final brief-tweet uploads.

- Optional surplus beneficiary. A miner names a hotkey with
  `BITCAST_X_MINER_SURPLUS_BENEFICIARY` (chart value `surplusBeneficiary`). The miner commits it as
  a `surplus_beneficiary` batch event with its next batch, and validators then give that hotkey
  the miner's surplus weight while the miner keeps its floor weight. Any registered hotkey may
  receive it, including the burn UID. Unsetting the value commits a clearing event.

### Breaking changes

- Mechanism-1 weights are floor-first again. Each miner's daily USD floors are converted to weight
  at the block's pricing snapshot first, so its emission is worth what it owes creators. The surplus
  left over is split by tweet-score share. When floors exceed the emission value they are paid pro
  rata. The snapshot reads alpha's moving-average price (`SubnetMovingPrice`) and the miner emission
  from finalized chain state, and TAO/USD from CoinGecko. A failed TAO/USD request reuses the last
  quote for up to 7,200 blocks (a day), also after a restart; without a price, weights fall back to
  floor proportions. This replaces the pure score-share allocation that `weight_score_blend=1.0`
  selected on main since 2026-09-16, which could leave a miner's emission below its floors.
  `BITCAST_X_WEIGHT_SCORE_BLEND`, `rewards.aggregate_productive_weights` and
  `RewardCoordinator(score_blend=...)` are removed; use `allocate_floor_first_weights`. Each cycle's
  split is stored in a rollback-safe `weight_allocations` table.
- The surplus is no longer split by score share. Each miner is paid 115% of its daily USD floors,
  and the miner with the largest floors (the lowest UID on a tie) receives everything left. A
  shortfall now starts once the emission value is at or below 115% of total floors, and pays floors
  pro rata as before. `funding_ratio` is measured against the paid 115% of floors. A miner's surplus
  is everything it is paid beyond 100% of its floors: its 15% bonus, plus the remainder for the top
  miner. `floor_weights` in `weight_allocations` record 100% of floors. Upgrade every validator
  together so they set the same weights.
- Miner schema 4 rebuilds the miner event table to admit surplus-beneficiary events. It is
  forward-only: the first start logs `upgraded miner state schema 3 -> 4`, and 3.0.0 cannot open the
  database afterwards, so back up the miner before upgrading.
- Remove unused validator and protocol APIs: the block-scan store methods (`persist_block`,
  `scanned_block`, `commitment_for_sequence`, `next_commitment_sequence`) and the `start_block`
  store argument, `ValidatorStore.cursor`/`record_error` (which wrote a column nothing read),
  `ClaimLedger`/`ClaimRecord`, the test-only reward wrappers (`assign_tweets`, `apply_v2_bonuses`,
  `calculate_rewards`), `HistoricalQualificationChecker` (use `QualificationReader.eligible`),
  `auto_update_enabled`, `AttributionScorer.score(cached_evidence=...)`, the publisher's unused
  `miner_uid` argument, ignored `snapshot_id` store arguments, the `title`/`ecosystem_id` campaign
  field aliases and `CampaignFeed.protocol_version`. `ShadowResultPublisher` now requires its
  `preview_store`. Startup no longer re-runs a contract backfill that every schema-6 database has
  already applied.
- Remove the remaining legacy compatibility code: `MiningProtocol.LEGACY_CONNECTION` and its
  retirement guard, the v3 manifest fallback, v2 full-feed parsing, `CampaignFeedClient.cached()`,
  and the unused `max_referral_amount` map field. Clients read only the v5 manifest; retired v3/v4
  URLs are redirected to it. Earlier map caches stay usable and feed caches are refetched; an
  unreadable or retired feed fails the validator cycle instead of stopping the process, and a stored
  legacy contract is quarantined rather than failing every cycle.
- Reshape miner store and engine internals: `MinerStore.preview_batch` becomes `batch_draft`,
  `receipts(event_id=...)` becomes `receipts(event_ids=(...))`, `MinerStore.enqueue` requires its
  queue bounds (`MinerEngine.enqueue` supplies them from the batch policy), `resume_history` moves
  from `MinerEngine` to `MinerStore`, and `current_history_id`, `history_has_batches`,
  `start_history` and `submission_id` are removed. `MinerSdk`,
  `MinerControlService` (including its `CampaignSource` fallback), `config.QUALIFICATION_OWNER_HOTKEY`
  and the miner HTTP API are unchanged.
- Replace chat-model brief evaluation with JEV through OpenRouter. One JEV request per tweet scores the
  campaign's prompt-version rules (v1, v2, v5, v6) as separate yes/no gates beside a final verdict
  and a product-identity check; required tags and links are checked in code, and the tweet passes
  only when every check passes. Each version's request is pinned by a golden digest. Verdicts share
  the durable evaluation cache, and provider failure defers settlement during the evidence grace
  period rather than rejecting content. Validators retain their existing
  `BITCAST_X_OPENROUTER_API_KEY`, which is required when production outputs are enabled; no separate
  TypeSafe key is needed.
  `BITCAST_X_LLM_PROVIDER`, `BITCAST_X_CHUTES_API_KEY` and
  `BITCAST_X_LLM_NUM_CHECKS` are removed, along with `LlmBriefFilter`, `parse_brief_evaluation`
  and the `bitcast_x.prompts` markdown prompt generators. A validator configured only for Chutes
  must set `BITCAST_X_OPENROUTER_API_KEY`, and should also set `BITCAST_X_LLM_PROVIDER=openrouter`,
  which 3.0.0 still reads, while a rollback is possible.

### Compatibility

- Validator schema 6 is unchanged; 3.1.0 adds a rollback-safe `weight_allocations` table. Miner
  schema 4 is described under breaking changes.
- Validators before 3.1.0, including 3.0.0 from `main`, quarantine a batch carrying a
  surplus-beneficiary event, so every validator must upgrade before a miner names a beneficiary.
  A validator can roll back to 3.0.0 only until it has stored a designation; after that, roll
  forward.
- Automatic source updates following `origin/main` activate this release at merge time. A
  validator whose settings it would refuse stays on its current release and logs why every update
  interval. See the
  [upgrade guide](docs/upgrade-3.0.md#upgrading-a-node-that-runs-300-from-main).

### Changed

- Publish JEV brief-check reasons in plain language for creator dashboards, including missing
  required mentions and links. Keep model scores in the stored audit breakdown and make generic
  rejections explicit when no specific unmet requirement is known. Decisions and thresholds are
  unchanged.
- Final and preview reconciliation load the verified batch history once per pass, grouped by
  campaign, instead of reloading and re-hashing the whole history for every campaign. The
  reconciler keeps qualification answers for fixed past blocks, and for the moving preview block
  only the latest block's, so long-running previews no longer grow it per cycle.
- Engagement scoring looks up relationship edges in a sparse map built once per campaign pool,
  instead of allocating a dense N×N matrix for every tweet (about 376 MB per tweet on the live
  indie_hacker map). Scores are bit-identical; scoring 400 tweets on that map drops from 7.8 s to
  0.4 s and peak memory from 523 MB to 143 MB.
- Reward tuning values (performance bonus per metric, featured multiplier, featured pool size) are
  module constants instead of repeated keyword defaults. When no featured tweet was pinned, the
  published `selection_pool` now uses the same view-rank order as a pinned selection (it was
  previously sorted by tweet ID); the selected tweet is unchanged.
- Oversized campaign-feed, miner and LLM responses all raise `ResponseTooLargeError` from one bounded
  reader. An oversized campaign feed previously raised a bare `ValueError`.
- Validator settings logic lives in `config.py`: one `missing_validator_settings()` rule used by
  the startup check, the economics on/off decision and the PM2 launcher (the copies disagreed on
  empty strings). All three require the existing OpenRouter key for JEV. The env templates no
  longer pin the tweet-length limit or the weight cadence and version key; existing `.env` files
  that set them keep their values, so remove those lines to follow release defaults.
- Miner claims fetch the central campaign once per request.
- Miner submission no longer decodes every stored submission, and result polling skips the central
  API when nothing is pending. Batch selection uses one store read and a binary search instead of
  one write transaction per candidate; batch bytes are unchanged. Receipt listings parse each batch
  once and read referenced claims in one query.
- Miner API error codes are typed instead of derived from message text; codes, statuses and
  messages are unchanged. `run-miner` and `run-miner-api` share one validator-permit check,
  protocol app and commitment loop. The miner store uses the shared SQLite helpers.
- `config/miner.env.example` states the enforced 64-character minimum for
  `BITCAST_X_MINER_API_TOKEN`.
- Remote Loki log forwarding no longer runs with the placeholder token, which could not
  authenticate: it starts once `BITCAST_X_LOKI_TOKEN` is set, using the shared URL and username
  unless they are overridden. Setting `BITCAST_X_LOKI_URL=` still disables it.
- The miner's public `/health` reports `source_revision` beside `version`, as the validator's does,
  so operators can tell builds that share a version number apart.

### Fixed

- The pricing snapshot reads the miner share from the subnet's `SubnetEmissionWeights` at the
  weight block instead of assuming 41%. Since SN93's owner pays gamma shares to other subnets the
  miner slot is 40.70%, so the old constant overstated the emission value by 0.74% and underpaid
  every miner's floors by that much, giving the difference to the top miner. Weights change
  by that much once validators upgrade; an unreadable split fails the snapshot closed, as other
  unusable emission inputs do.
- Automatic updates no longer swap in a release whose validator refuses to start. The candidate
  check now also runs the startup settings check, so a validator missing a setting the candidate
  requires keeps running instead of being stopped and restored every update interval.
- A miner database in the validator's state directory no longer blocks validator updates. Only
  the validator updates itself, so the candidate check now reads only the validator database.
- A restarted auto-update supervisor resumes its activated release. It discarded the activation
  record, because a virtualenv's python links outside the release, and ran the invoking checkout's
  code until its next update check. Because the supervisor runs from that checkout, the fix applies
  once the checkout itself is updated; until then the validator logs a warning at startup.
- A claim whose draft exceeds 20,000 characters once NFKC-normalized is refused (422 from the
  miner API). Its reveal is stored normalized and re-checked on every read, so such a claim could
  be created but never read back to build a batch, after which no event from any creator committed.
- Campaign feed caches left by earlier releases stay usable. A torn or retired-format
  `campaign-feed.json` is now downloaded again instead of failing every cycle until an operator
  deleted it, and the map-binding bootstrap reads map references from any manifest version.
  Cached ecosystem maps that still carry the retired consumer-only `max_referral_amount` default
  are reused rather than all downloaded again on upgrade.
- Settlement no longer freezes a campaign without a tweet whose evidence a provider briefly could
  not return. Validators whose fetch failed froze different rewards, and for a pinned tweet no
  featured bonus, from validators whose fetch succeeded, for the campaign's whole emission window.
  Settlement now waits up to 900 blocks (three hours) for missing evidence, leaving that campaign
  out of weights meanwhile, then settles without what is still missing. A failed tweet lookup is
  retried after an hour rather than six, so the wait can still recover it.
- Validators submit weights before publishing final results. A campaign whose final payload could
  not be built, such as one whose rewarded miner had deregistered, stopped weight submission for
  every campaign until its emission ended.
- Settlement no longer drops a tweet because its engagement lookup failed. From 2026-10-09
  Desearch's quote search timed out for nearly every tweet (see the next entry), and once the
  900-block grace period ended every affected tweet was settled out of its campaign (15 of `125_exploit`'s 16 accepted tweets), although the tweet
  and author were confirmed and the baseline they fix is about 95% of a typical score. After the
  grace period, and in previews, such a tweet is now scored from its baseline and the engagers that
  were fetched. Tweets whose post cannot be fetched are still left out.
- Validators no longer search for quotes of a post whose own quote count is zero. Since 2026-10-09
  Desearch has held a search with no matches for about 30 seconds before answering, longer than the
  15-second request timeout, so the quote search for every unquoted post, nearly every campaign
  tweet, failed and left its engagement unavailable. Scoring now reads the post first and skips
  the search when the post reports no quotes, which yields the same engagers a completed empty
  search would. Previews still search for a featured tweet's quotes, because its engagement
  refreshes hourly while its cached post can be a day old.
- Validators submit weights before refreshing open-campaign previews. Previews refetch X evidence
  for every open campaign, and while Desearch's quote search was timing out a preview pass took
  over two hours, so weights waited for it and, because the cadence check reads the cycle's start
  block, were submitted only every other cycle.
- Final result payloads now sign the form ingestion verifies. Payloads rewarding UIDs of different
  digit counts (for example 9 and 10) failed signature verification with 401 and were resent every
  cycle without being accepted.
- Both miner modes apply one endpoint-advertisement rule. The chain rate-limits serve calls (50
  blocks on SN93), so a restart soon after the last advertisement cannot re-advertise: `run-miner`
  used to exit and crash-loop until the limit passed, while `run-miner-api` logged the failure and
  reported ready even when the chain advertised a different endpoint or none, leaving the miner
  unreachable. A rejected advertisement is now accepted only when the chain already advertises
  this exact endpoint; otherwise startup fails and the supervisor retries.
- Retrying a miner submission with the same `Idempotency-Key` but a changed `external_id` now
  returns `409 idempotency_conflict`, as documented and as claims already did. It previously
  returned the existing submission and silently ignored the new input.
- A miner that queued two submissions citing the same claim before its next batch committed could
  no longer commit anything: the batch revealed that claim twice, which every batch validation
  rejects. A batch now reveals each claim once; validators already let at most one of the
  submissions consume the claim. An affected miner recovers on its next commit attempt.
- An unreadable preview cache entry (for example after an evidence model change, or a malformed
  timestamp) is now a cache miss that is fetched again. It previously aborted the whole validator
  cycle before weights, or stopped the process.
- A pinned featured tweet no longer freezes its campaign contract or holds back settlement. Campaign
  edits are adopted until economics settle; if an edit leaves the pinned tweet ineligible, that
  campaign settles without a featured bonus instead of deferring every campaign's economics and
  weight submission for the rest of the emission window. Replaces the pin-release logic and its
  `store_audit_events` table; the pinned tweet is never replaced by a different one.

### Security

- Removed the `diskcache` dependency, which has an unpatched unsafe-pickle advisory
  (CVE-2025-69872). Validator preview state now lives in a JSON table in `preview.sqlite3` instead
  of the `preview-cache` directory. On first start the validator imports the existing entries off
  its event loop, loading only plain values so no stored code can run; an interrupted import runs
  again on the next start, and an unusable old cache never blocks startup. The old directory is
  left unchanged so a rollback keeps its preview state. Delete it once rollback is no longer needed.
  Entries no preview has written for 14 days, which belong to closed campaigns, are dropped, so the
  store stays bounded as diskcache's size limit kept the old cache.

## [3.0.0] - Untagged; `main` reported it from 2026-09-08

### Added

- Helm chart for running one miner on Kubernetes (`charts/bitcast-x-miner`): `run-miner` or
  `run-miner-api`, state on a PersistentVolumeClaim, the hotkey mounted read-only from an existing
  Secret, and the advertised `publicIP:port` kept identical end to end. Optional: `/api/v1` on
  its own port (`minerApi.port`, needs `BITCAST_X_MINER_API_PORT` support in the image) behind a
  ClusterIP Service and a TLS Ingress, and `extraVolumes`/`extraVolumeMounts`. CI lints and
  renders it and asserts each refusal.
- Configurable `weight_score_blend` validator setting, allocating the mechanism-1 weight vector
  between campaign floors and miners' deduplicated tweet-score shares. **The default is `1.0`:
  allocation is purely on content value**, independent of carried campaign floors. Operators may
  set a lower value to blend floors back in; creator reward floors, payouts, and the burn fallback
  are untouched.

### Breaking changes

- Retire `legacy_connection` campaign execution, connection collection, legacy reward and referral
  emissions, legacy pricing, and temporary treasury routing. A feed containing a retired campaign
  aborts the entire validator cycle before campaign scoring, result publication, or weight submission.
- Remove `legacy-state-info`, the `bitcast_x.legacy` and `bitcast_x.validator.legacy` Python modules,
  `BITCAST_X_LEGACY_*` settings, provider search/reply methods, and legacy scorer extension arguments.
  These incompatible operator and package changes require a software major release. See the
  [upgrade guide](docs/upgrade-3.0.md) for the affected interfaces and migration steps.

### Compatibility

- The retirement does not change the miner application `/api/v1` contract, canonical batch hashes,
  `DX2`/`DX3` commitments, `/v2/batches` or `/v3/batches`, or preclaim reward calculations. Historical
  `legacy_connection` records remain readable. Miner schema 3 and validator schema 6 are unchanged.
- Existing legacy archives are left in place. Historical settlement remains separate from validator
  campaign emissions. Automatic source updates following `origin/main` can activate this removal
  at merge time; they do not wait for a release tag or stop at a software major-version boundary.

### Changed

- Cache the miner qualification snapshot for 60 seconds and reuse a fetched campaign during direct
  submission, reducing repeated upstream reads.

### Fixed

- Release featured-tweet selections that an adopted campaign edit excludes — for example a moved
  scoring window that no longer contains the pinned tweet — instead of deferring the campaign's
  final economics (and weight submission) for the rest of the emission window. The decision is
  recorded in a new validator store audit table.
- Exclusive direct campaigns accept already-published tweets during the evaluation-day grace
  period only when the creator was historically eligible and the submission is committed no later
  than the campaign's scoring-close block.

## [2.2.0] - 2026-08-31

### Added

- A miner hotkey can recover from lost local commitment state with the explicit `resume-history`
  operator command. The command generates the history ID itself; no validator cursor or sequence
  number is operator input.
- The first signed `DX3` batch is the atomic future-only boundary. Validators preserve accepted
  history, reject reused history IDs, and isolate claims across histories.

### Compatibility

- This is a coordinated miner-validator protocol rollout. Validators without `DX3` support will
  quarantine a resumed miner until upgraded; ordinary `DX2` histories remain
  unchanged.

## [2.1.0] - 2026-08-22

### Added

- The authenticated miner application API now exposes the complete versioned `/api/v1` contract
  for third-party products, including enabled ecosystems, leaderboard reads, idempotent creator
  claims and submissions, and stable upstream error envelopes.

### Compatibility

- `/api/v1` is a public integration contract. Existing fields and semantics remain supported for
  the lifetime of v1; incompatible changes require a new path version and an overlap window.

### Changed

- The generic brief-instruction compliance prompt is available as version 6. Version 1 retains its
  original byte-stable sponsor evaluation, and retired prompt versions 3 and 4 remain unavailable.

### Fixed

- Finney miners and validators now use the qualification schedule bundled with the reviewed
  release, preventing stale environment files from silently retaining obsolete eligibility rules.
- Miner-hotkey stake qualification now counts all alpha staked to the miner hotkey on the subnet,
  rather than only stake supplied by the hotkey's controlling coldkey.

## [2.0.0] - 2026-08-13

### Added

- Bittensor v11 reference miner, authenticated miner API, and validator implementation.
- Self-contained protocol, compatibility, and operator documentation.
- Container and PM2 source-install paths with role-specific configuration examples.
- Durable state inspection, backup, recovery, shadow reporting, and upgrade safeguards.

### Changed

- Source-install automatic updates are explicit opt-in.
- Package and container release metadata now identify the same immutable software release.
- Production validators publish signed campaign results and submit mechanism-1 weights by default;
  either output can still be disabled explicitly for diagnostics.
- Enabled production outputs now fail at startup when required reconciliation providers are not
  configured, instead of running as an ingestion-only validator.

### Compatibility

- Current protocol boundary versions remain those listed in `docs/protocol.md`; the `2.0.0`
  software release does not renumber those independent contracts.
- Earlier development builds reported package version `0.1.0` and did not carry a public release
  compatibility commitment.
