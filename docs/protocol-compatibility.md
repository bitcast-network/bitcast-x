# Miner-validator compatibility policy

This policy governs changes to the behavior defined by the local
[Bitcast X v3 protocol](protocol.md). Both documents are versioned with each release of this
repository.

Validator-to-miner transport version `2` is the first Bitcast X v3 wire version. Transport version
`3` adds the finalized block and extrinsic index beside each otherwise unchanged complete batch. The campaign feed,
commitment envelope, canonical batch hashes, signed batch request/response and attribution reason
strings are consensus-visible contracts.

- Validators reject unsupported protocol versions, malformed extra fields, broken sequence links
  and changed historical batches. They do not guess through incompatibility.
- The first signed `DX3` batch is an atomic recovery boundary. Updated validators preserve their
  accepted prefix and accept a new, never-before-used history ID only at sequence 1 with no
  previous hash. Each history remains internally append-only and a closed history cannot be
  reactivated. Older validators quarantine `DX3`; they must be upgraded during the rollout.
- Resumes are future-only. Claims and submissions must belong to the same side of the latest
  verified history boundary. Existing verified batches and positive campaign economics remain immutable.
- Campaign manifest v5 adds optional `required_link` and retains the required positive
  `max_members` cutoff. Upgraded clients read v5 only; explicit retired v3/v4 URLs map to v5.
  A cached v4 manifest is a cache miss. The publisher continues serving unchanged v4 for
  validators not yet upgraded: briefs must not set `required_link` until validators have upgraded,
  because only upgraded validators enforce it. Miners upgrade by hand to read v5.
- Campaign records omit unset `required_link` when serialized, preserving old contracts,
  reconciliation rows and publications byte-for-byte. No validator database schema change is needed.
  A rollback after storing campaigns with a populated `required_link` is not safe: old strict
  models cannot read that new contract or the new `required_link_missing` reason.
- Campaign manifest v6 adds optional `client_whitelist`, and allows a null `max_members` only
  alongside it. Upgraded clients read v6 only; explicit retired v3/v4/v5 URLs map to v6, and a
  cached v5 manifest is a cache miss. The publisher keeps serving v4 and v5 unchanged and leaves
  client-whitelist campaigns out of them, so validators that have not upgraded skip those campaigns
  rather than apply pool-rank eligibility. Briefs must not set `client_whitelist` until validators
  have upgraded. Records omit an unset whitelist, so existing contracts stay byte-identical and the
  validator database schema is unchanged. No reason string is added: a creator outside the
  whitelist fails as `creator_not_eligible_for_campaign`. Rollback is safe until a whitelist
  contract is stored. With a whitelist, a missing `max_members` is a contract change, not the
  pre-cutoff placeholder that stored contracts may still compare equal through.
- `required_link` evidence is the links written out in the post text plus the destination of
  every `https://t.co/<alphanumeric>` short link, each looked up once with a cached HEAD that
  never follows redirects; only an absolute HTTP(S) redirect destination is accepted. Desearch URL
  entities are not used because they omit links past the first 280 characters of long posts.
  `t.co` is undocumented X behavior (it answers our default User-Agent with a 301, a browser
  User-Agent with an HTML page), so a change there stalls link-required campaigns. Lookup failures
  defer the campaign during the 900-block evidence grace, then leave the tweet pending rather
  than rejecting it. Preview and final reconciliation share the persistent cache, so previews
  look links up long before settlement; campaigns without a link requirement never look up links.
- Adding the first published cutoff does not rewrite a campaign with a positive reward allocation.
  Once positive economics exist, changing the cutoff is a campaign-contract mutation and is
  rejected. A zero-value campaign remains provisional and adopts the latest published cutoff.
- Miners must retain every committed complete batch through campaign end, reconciliation, the
  seven-day emission period and the audit-retention window.
- Additive internal database or operator API changes do not change the protocol version. Miner
  schema version 4 and validator schema version 6 key batches by history ID and are forward-only;
  schema 4 rebuilds the miner event table to admit surplus-beneficiary events. Create a verified
  backup before upgrading and restore that backup to roll back.
- Surplus-beneficiary event version 1 adds a third event kind to batches; a golden vector pins its
  canonical hash. Validators before software 3.1.0 quarantine a batch that carries it, so every
  validator must run 3.1.0 or later before a miner emits one. Changing the event fields or how a
  designation takes effect is a compatibility change.
- Weights are floor-first: each miner is paid 115% of its USD floors at the block's pricing snapshot
  and the miner with the largest floors receives the remainder. Alpha's price and the emission come
  from finalized chain state; only the TAO/USD quote differs between validators, so their vectors
  differ slightly and the chain's consensus reconciles them. Changing the weight formula or its
  pricing inputs requires a coordinated validator release.
- Immutable X-ID scoring is a validator-only, per-campaign activation:
  `opens_at >= 2026-11-16T00:00:00Z` selects ID matching; earlier campaigns retain historical
  username matching even when evaluated later. All validators must deploy the scoring release
  before that boundary. Miner transport, signed events, canonical hashes, envelopes, and manifest
  versions are unchanged; no miner upgrade is required for this activation.
- Brief-tweet uploads add `author_x_id` alongside display `author` in previews and final results.
  Consumers should use the immutable ID for identity and retain the handle for display.
- ID engagement evidence uses its own `engagements-x-id` cache namespace and never reinterprets
  username-only cache entries as IDs. Frozen positive scores and allocations remain unchanged.
  Removing the legacy scoring path requires both finalization of every pre-cutover campaign and
  preservation of historical replay with its original rules, evidence and map versions.
- New attribution reason strings may be added without changing the wire version when they refine
  an existing rejected outcome without changing acceptance. Consumers must preserve unknown reason
  strings and provide a generic rejection fallback rather than treating the enum as closed.
- An additive prompt version does not change the miner-validator wire version when existing
  JEV requests remain byte-stable, the campaign selects the new version explicitly, and a golden
  digest pins its exact text. Removing or rewriting a prompt version remains a compatibility change.
- Final `preclaim_v2` publications keep attribution and economic disposition separate: each
  attribution decision includes `reward_status`, `reward_reason` and `daily_usd_floor`. Preview
  publications leave the economic disposition pending. Final publications also retain a pending
  disposition for an individual tweet whose required evidence was unavailable; independently
  verified tweets still freeze. Legacy `alpha_target` and `weight` fields are null because
  preclaim economics do not share their established meanings.
- Attribution, score, reward, and successful publication rows with no positive USD allocation are
  retryable state, not a compatibility boundary. Validators replace that state on each successful
  cycle, adopt the latest complete record for the same campaign ID, and use payload-addressed
  preview run IDs for replaceable status updates. The first positive per-tweet daily USD allocation
  makes the complete campaign result immutable across restarts and feed snapshots.
- A pinned featured tweet fixes only which tweet is announced; it never freezes the campaign
  contract or delays settlement. Final rewards apply the bonus to the pinned tweet when it still
  qualifies and otherwise settle without one, never substituting a different tweet. Validators keep
  the pin's recorded contract current and clear an unused pin when rewards freeze, so earlier
  releases that validate the pin remain safe rollback targets.
- Any change to canonical encoding, hash domains, batch/event fields, matcher normalization or
  thresholds requires a new protocol version and golden vectors. The coordinated `DX3` rollout is
  the explicit exception to an extended overlap because every current miner and validator is
  expected to upgrade together.
- Submission event version 3 adds `creator_x_id`. Validators replay historical version-2 events
  without changing their canonical hashes. For exclusive campaigns, version-2 direct submissions
  are accepted only when committed before block `8,920,000`; version-3 creator binding is mandatory
  at and after that activation block. Miners must emit only version 3 after upgrading.
- During an overlap, validators may read explicitly supported old and new versions but must produce
  one deterministic decision for each campaign according to the latest published `mining_protocol`
  until that campaign has a positive reward allocation.
- Miners retain `/v2/batches` as a position-free compatibility endpoint during the v3 overlap. New
  validators use `/v3/batches`; miner-reported positions are untrusted hints and must match the
  exact finalized extrinsic and on-chain envelope before a cursor advances.
- `legacy_connection` campaign execution is retired after its final emission window ended on
  2026-09-01, and the value is no longer accepted: a live legacy campaign fails the validator cycle
  closed, and a stored legacy contract is quarantined if read. Preclaim batch history and transport
  compatibility are unaffected.
- Removing a version requires published notice longer than the maximum campaign plus retention
  window and evidence that no live campaign references it.

Bittensor SDK compatibility is separate from the Bitcast wire version. This release pins SDK
`11.0.2`; upgrades require real local Subtensor conformance for endpoint advertisement, finalized
commitments, historical reads, btauth and `SetWeights` intent construction before merge.
