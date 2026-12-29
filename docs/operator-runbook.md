# Bitcast X v3 operator runbook

Bitcast X v3 ingests miner commitments, reconciles campaigns, calculates and persists the complete
weight vector, publishes the signed DEEBLY payload, and submits mechanism-1 weights by default.
Operators can set `BITCAST_X_ENABLE_DATA_PUBLISH=false` or
`BITCAST_X_ENABLE_WEIGHT_SUBMISSION=false` for an intentional diagnostic run.

## Retired legacy campaigns

Software 3.0.0 removes operator commands and Python interfaces as well as campaign execution.
Read the [3.0 upgrade guide](upgrade-3.0.md), including the effect on source auto-updates, before
deploying it.

The final `legacy_connection` campaign (`074_nodexo`) ended its emission window on
2026-09-01. Validators now process `preclaim_v2` campaigns only. A feed that reintroduces a
legacy campaign fails the cycle before scoring, publishing, or submitting weights; restore the
canonical feed instead of changing an old campaign's protocol.

The legacy engine, connection collector, reward replay, referral emission logic, pricing calls,
and temporary treasury routing have been removed. No imported connection database, reward
snapshot directory, or cumulative tweet store is required to run a validator. Remove the old
`BITCAST_X_LEGACY_*` environment settings when updating deployment configuration.

Retain existing archived state for audit and rollback. Retirement does not delete database rows,
change frozen campaign contracts, or settle historical obligations. The payments service still
handles unpaid historical referral records independently of subnet campaign emissions.

Keep `validator.sqlite3`, miner history, campaign caches, preview state, and wallets across
upgrades. Protocol-v2 signed commitments and `/v2/batches` compatibility remain necessary to
verify already committed preclaim history; they are separate from retired legacy campaigns.
Preview state is kept in `preview.sqlite3`. A `preview-cache` directory left by an earlier
release is imported on first start and can be deleted once rollback is no longer needed.

Campaign clients now read `https://bitcast-api.bitcast.network/api/v2/public/x/campaign-manifest-v6`.
Explicit retired v3, v4 and v5 feed URLs are automatically mapped to v6; old manifest caches are
refetched. Upgrade validators before publishing any brief with `required_link` or
`client_whitelist`; v4 and v5 remain available to older validators but leave out client-whitelist
campaigns, and v4 does not expose `required_link`. Upgrade miners by hand.
The validator stores resolved t.co destinations in `short-links.json` beside `validator.sqlite3`.
Preview and settlement share this bounded, atomically written cache; unreadable files are logged
and rebuilt. Backups need not include it, but retaining it avoids repeat HEAD requests. The
validator database schema is unchanged. Resolution failures use the normal evidence grace and
pending rules. Roll back before storing link-required campaign contracts, not after.

### Desearch activity budget

New preclaim submissions receive a replaceable pre-close verification preview. Preview tweet and
engagement evidence is stored separately from consensus state and uses the v2 refresh schedule:
hourly for tweets under one hour old, every four hours until 24 hours old, and daily thereafter.
Once a featured tweet is pinned, its engagement identities refresh hourly until scoring close;
other old tweets remain on the daily schedule. Unavailable evidence is retried no more than once
per minute, and unchanged preview payloads are not republished. Preview rows include mutable
performance-bonus percentages and breakdowns for the currently selected campaign tweets, but their
USD targets remain zero. At the first healthy preview on or after one day before `closes_at`, the
validator durably pins and publishes the deterministic featured tweet. Failed ingestion retries the
identical payload after one minute. The pin never changes to a different tweet. Settlement fetches
fresh evidence before assigning tweets and freezing rewards, then applies the featured bonus to the
pinned tweet if it still qualifies; otherwise that campaign settles without a featured bonus. A pin
never delays settlement. If a provider cannot return a tweet's evidence, settlement waits up to 900
blocks (about three hours) for it and weights leave that campaign out meanwhile. After that the
campaign settles without tweets whose post still cannot be fetched; a fetched tweet whose
engagement lookup is still failing settles on its baseline and the engagers that were found, and
the validator logs `scoring tweet with incomplete engagement evidence`.

Quote searches are spaced to `BITCAST_X_DESEARCH_SEARCHES_PER_MINUTE` (default 3), because Desearch
serves X search from capacity its customers share and refuses bursts. A refused search (HTTP 429) is
free; it is asked again after the wait Desearch gives. Searches run before weights are set, so after
eight failures in a row they pause for five minutes and report unavailable without a request, as
they do while Desearch asks for a wait of more than a minute. Desearch asks an account to keep to
about 10 searches a minute, so lower the rate if several services share the key. Settling 23 quoted
posts takes about eight minutes at the default.

### Floor-first weights and pricing

Weights pay each miner 115% of its USD floors and give the rest to the miner with the largest
floors (see the [protocol](protocol.md#floor-first-weights)). Each cycle reads alpha's
moving-average price and the miner emission at the finalized block and requests TAO/USD from
`api.coingecko.com`, so validators need outbound HTTPS to it. A failed request reuses the last
quote for up to 7,200 blocks (a day), including across a restart, because the quote is read back
from `weight_allocations`. After that the cycle logs `pricing unavailable; weights follow floor
proportions` and splits all weight by floors until a price returns. Each block's split (pricing
inputs, emission value, total floors, funding ratio, and per-UID floor, surplus and donated weight)
is stored in the `weight_allocations` table and logged as `floor-first weights`. A funding ratio
below 1 means the paid floors exceed the emission value and floors are being paid pro rata.

Miners set `BITCAST_X_MINER_SURPLUS_BENEFICIARY` to give their surplus weight, everything they are
paid beyond 100% of their floors, to another registered hotkey. The designation is committed with
the miner's next batch.

## Runtime contract

- Use the immutable image tag or digest produced from a reviewed `main` commit; never deploy
  `latest` as the rollback reference.
- Point `BITCAST_X_STATE_DIR` at operator-owned persistent storage; SQLite databases, WAL files and
  the campaign feed cache and immutable map-binding record live there. Preserve the complete
  directory across upgrades so an already-accepted ecosystem run cannot be rebound to new content.
  On the first upgraded fetch, verified maps from the pre-binding cache are imported automatically.
- Point `BITCAST_X_WALLET_PATH` at an existing Bittensor wallet directory. Containers may either
  mount that directory or receive `HOTKEY_DATA` through their runtime secret provider.
- Run as UID/GID `10001`. Miner HTTP is port `8095`; validator operations are port `8096`.
- Supply secrets through the runtime secret store. Never place wallet material, Desearch keys or
  signed payloads in the image or environment example file.

Batch ingress reads at most `BITCAST_X_MAX_REQUEST_BYTES` (default 16 KiB) within
`BITCAST_X_REQUEST_TIMEOUT_SECONDS` (default 15 seconds), including chunked requests.
Permit changes can take up to 12 seconds to reach the miner's authorization snapshot.
Validators skip nonpublic or nonliteral advertised IPs; local test clients may still explicitly
construct their test endpoints without using production discovery.

The validator RPC must provide finalized historical reads for miner-reported commitment blocks.
Startup does not scan a block range: it asks each miner for batches beyond the durable per-miner
cursor, verifies only their reported blocks, and checks that the resulting sequence and hash equal
the miner's latest on-chain commitment. An unavailable miner retains its prior cursor and is retried
on every later cycle. Miner availability and protocol failures are isolated: verified histories
continue through reconciliation and the validator remains ready. Do not advance a miner cursor
manually.

Finney netuid 93 qualification history ships in the reviewed software release and cannot be
overridden by a stale environment file. Upgrade the release to adopt an appended rule. Each entry
has an immutable `version`, owner hotkey, conviction threshold, optional owner-to-miner self-stake
threshold and `effective_block`; the compatibility-named self-stake value is the aggregate alpha
staked to the miner hotkey on the subnet, from any coldkey. Never replace an earlier entry, because
validators use the rule active at each claim, submission and scoring-close block.
`BITCAST_X_QUALIFICATION_*` overrides remain available only for other networks and local tests.

## Start and verify

Use `config/miner.env.example` or `config/validator.env.example` for a minimal role-specific
installation. The root `.env.example` remains the exhaustive reference. Optional remote logging
settings are in `config/remote-logging.env.example`; validator evidence/OpenRouter credentials are in
`config/providers.env.example`.

```bash
docker run --rm bitcast-x:<version> --help
docker run --rm --entrypoint id bitcast-x:<version> -u
docker run --rm --entrypoint python bitcast-x:<version> \
  -c 'import bitcast_x; print(bitcast_x.__version__)'
```

For normal operation, either inject `HOTKEY_DATA` from a secret provider or mount an existing
wallet whose hotkey is readable by container UID 10001:

```bash
docker run --rm \
  --mount type=bind,src=/absolute/path/to/wallets,dst=/var/lib/bitcast-wallets \
  --mount type=bind,src=/absolute/path/to/state,dst=/var/lib/bitcast-x \
  bitcast-x:<version> run-miner
```

Run one role per container:

```bash
bitcast-x run-miner
bitcast-x run-validator
```

For a direct Python installation, `run-validator` does not update itself by default. Set
`BITCAST_X_AUTO_UPDATE=true` to opt in. It fetches `BITCAST_X_AUTO_UPDATE_REF` (`origin/main` by
default) on a jittered interval, accepts only a fast-forward commit, builds the candidate in an
isolated worktree and locked virtual environment,
and switches only after the candidate becomes healthy. It does not modify the invoking checkout,
the active environment, `BITCAST_X_STATE_DIR`, imported legacy files or campaign caches. A dirty
tracked checkout is left running and is not updated. Containers remain immutable and do not
self-update by default.

Only `run-validator` updates itself; miners are always upgraded by hand. Automatic updates reject any
candidate that changes the existing validator database schema version, or whose validator would
refuse the current settings at startup (for example a missing `BITCAST_X_OPENROUTER_API_KEY`). The
running validator is left untouched, and the reason is logged with `automatic update check failed`
every interval until it is fixed. A miner database sharing the state directory is not checked. A
reviewed, rollback-compatible additive table may retain the existing version; candidate checks
exercise that extension on a disposable database copy before activation. Deploy forward-only schema
releases manually using the backup procedure below.

The supervisor itself runs from the invoking checkout, which updates never change. Before 3.1.0 a
restarted supervisor ignored its activation record and ran the checkout's code until its next update
check, and if that older code could not start, the supervisor exited with it. Update the checkout
once to 3.1.0 or later (`git pull --ff-only && uv sync --frozen --all-extras`) so a restart resumes
the activated release; until then a validator logs `auto-update checkout ... runs a supervisor older
than 3.1.0` at startup. A miner that runs from the same checkout moves to the new code at its next
restart, so back it up first. Prepared code and dependency environments
live only beneath `BITCAST_X_AUTO_UPDATE_DIR`; never point that directory at the state directory.
Operate direct installs beneath systemd, PM2 or another process supervisor so a fatal validator
error is restarted even when no update is in progress.

### PM2 source install

PM2 runs the checked virtualenv executable in single-process fork mode. The ecosystem file contains
no secrets. For a validator, install Linux, Node.js 18 or newer, PM2, and `uv`, then run:

```bash
npm install --global pm2@latest
./scripts/setup-pm2-validator.sh
```

On first use, the setup script installs locked production dependencies and creates `.env` from the
validator and provider templates with mode `0600`. It substitutes usable wallet, state, and update
paths beneath the current home directory and never overwrites an existing `.env`. Edit that file to
select the existing wallet name/hotkey and add the Desearch and OpenRouter keys, then launch.
JEV brief evaluation uses the existing `BITCAST_X_OPENROUTER_API_KEY`; no TypeSafe key is needed:

```bash
./scripts/start-pm2-validator.sh
```

The launch script checks the required settings and wallet file, starts or restarts only
`bitcast-x-validator`, waits up to 60 seconds for local health, and runs `pm2 save` only after health
succeeds. Normal operations are:

```bash
pm2 status bitcast-x-validator
pm2 logs bitcast-x-validator --lines 200
pm2 restart bitcast-x-validator --update-env
pm2 stop bitcast-x-validator
```

`pm2 startup` prints the one privileged command appropriate for the host; review it before running
it. The checked policy restarts crashes after five seconds, stops after ten unstable restarts,
restarts above 2 GB, sends logs to `./logs`, and gives a validator up to 61 minutes to finish its
transactionally safe shutdown.

Before restart or upgrade, record `bitcast-x state-info` and `bitcast-x shadow-report`. Restart the
PM2 validator and require the same database integrity and frozen shadow hashes before allowing new
work. Upgrade and rollback use an explicit reviewed revision:

```bash
bitcast-x backup-state --output /absolute/path/to/backups/pre-upgrade
git fetch --tags origin
git checkout --detach <reviewed-release-tag-or-commit>
uv sync --frozen --all-extras
./scripts/start-pm2-validator.sh

# Roll back code and dependencies while retaining/restoring compatible state.
git checkout --detach <previous-release-tag-or-commit>
uv sync --frozen --all-extras
./scripts/start-pm2-validator.sh
```

If a release migrated state in a way the previous binary cannot read, restore the pre-upgrade
backup instead of opening the newer database with older code. Operators who also want PM2 for a
miner can use the checked `bitcast-x-miner` role in `ecosystem.config.cjs` with the miner environment
template; the helper scripts intentionally remain validator-only.

Miner liveness is `GET :8095/health`; readiness is `GET :8095/ready` and becomes 200 only after
the endpoint advertisement finalizes. A restart inside the chain's serving rate limit (50 blocks on
SN93) cannot re-advertise; the miner then starts only if the chain already advertises this exact
endpoint, and otherwise exits so its supervisor retries. Validator liveness is `GET :8096/health`; readiness is
`GET :8096/ready` and becomes 200 after one complete finalized reconciliation cycle. Metrics are
at `GET :8096/metrics` and contain only fixed-name process counters and the latest finalized block.

## Backup and restore

Create an online, transactionally consistent backup; do not copy a live `.sqlite3` file and its WAL
with ordinary filesystem tools.

```bash
bitcast-x state-info
bitcast-x shadow-report
bitcast-x backup-state --output /backups/bitcast-x/2026-08-05T120000Z
```

In a container, write the backup inside the state volume, which container UID 10001 owns (a fresh
bind mount such as `/backups` is root-owned, and the command fails with `PermissionError`), then
copy it off the volume:

```bash
docker exec <container> bitcast-x backup-state \
  --output /var/lib/bitcast-x/backups/2026-08-05T120000Z
```

`backup-state` copies `miner.sqlite3` and `validator.sqlite3`. It does not copy the validator's
preview cache (`preview.sqlite3`), which previews refill from X.

Verify every database reports `integrity: ok`, copy the backup directory off the node, and retain
its `manifest.json`. To restore, stop the node, move the current state directory aside (do not
overwrite it), copy the backed-up `.sqlite3` files into a new empty state directory, preserve
ownership for UID 10001, run `bitcast-x state-info`, then start the same image version that created
the backup. Upgrade only after the restored node catches up successfully.

## Recovering a miner that lost commitment history

Use this only when the configured hotkey can no longer extend the batch history already accepted
by validators. Ordinary restarts and upgrades must keep using the existing state database.

1. Stop creator traffic and the miner writer, but leave its state directory intact.
2. Back up the complete state directory and record the miner hotkey.
3. Upgrade all validators, then upgrade the miner to the release supporting `DX3` histories.
4. With the miner still stopped, rotate its local history once:

   ```bash
   bitcast-x resume-history \
     --confirm-hotkey <exact-configured-hotkey>
   ```

5. Record the returned history ID, then start the miner. Create a new
   claim; do not reuse any claim from before the boundary.
6. Require every validator to advance through the first resumed batch with no quarantine warning
   before reopening creator traffic.

The command is local, transactional, and idempotent until the first new batch is committed. It
persists the random history ID, preserves old rows for audit, marks pre-boundary pending operations rejected with
`history_resumed`, and clears local active claims. The first batch in the new history starts at
sequence 1 automatically and becomes the signed on-chain boundary. Running recovery again after
new batches exist creates another new history; it never alters either older history.

## Immutable X-ID scoring rollout

Deploy the coordinated validator release before `2026-11-16T00:00:00Z`. Each campaign's
`opens_at >= 2026-11-16T00:00:00Z` selects ID matching, including one opening exactly at
the boundary. A pre-cutover campaign retains username matching even if it closes, settles,
or is replayed later. No miner upgrade, manifest change, signed-event change, or transport
version change is required. Do not edit campaign dates to force activation.

ID engagement evidence uses `EngagementIdentity(x_id, username, kind)` and
`fetch_engagements_by_id`; its `engagements-x-id` cache namespace does not read the legacy
username cache. Keep display handles for presentation, not identity repair. Preview and final
brief-tweet uploads add `author_x_id` alongside `author`.

### Production deployment path

The production container deployment is owned by
[`bitcast-network/bitcast-infra`](https://github.com/bitcast-network/bitcast-infra), not this
repository's CI. The reviewed workflow is
`.github/workflows/rollout-x-validator-config.yml` (**Deploy X validator candidate**):

1. Record the prior task definition/image digest and complete the backup procedure below.
2. Dispatch that infrastructure workflow with `source_revision` set to the exact reviewed
   40-character lowercase Bitcast X commit SHA and `clear_uid60_state=false`. Complete its
   protected `production` environment approval; do not clear state for this scoring release.
3. The workflow builds or verifies that immutable revision in ECR `bitcast-x-validator`,
   verifies image/package identity, stops the old writer for a state backup, and rolls ECS
   cluster `bitcast`, service `bitcast-x-validator1`, to the candidate. Its reviewed task
   configuration runs `/entrypoint.sh run-validator`. It stops the previous SQLite writer
   before starting the replacement.
4. Retain the workflow's backup, task definition, source revision and image digest. Confirm
   readiness and compare both a pre-cutover campaign and an ID campaign against an independent
   validator before completing the coordinated rollout. This workflow targets validator1 only;
   other operators must deploy the same reviewed release through their own runtime path.
5. If rollout fails after the candidate could migrate state, the workflow leaves the service
   stopped. Restore the verified pre-upgrade backup before restarting an older image; do not
   bypass the stopped-writer protection.

### Finalized state and legacy replay retention

Normal restart does not rescore finalized raw evidence. `RewardCoordinator.freeze_scores`
loads the stored `ScoredAttribution` JSON for a finalized campaign; weight construction reuses
its stored rewards. `ValidatorStore` rejects changes to finalized scores and rewards. Keep
the finalized database and verified backups, rather than flushing caches or state to activate
the new scorer.

State loss/rebuild is different: after ingestion recovers verified batches, a retained feed
campaign whose settlement block has passed and whose finalized rows are missing goes through
`CampaignReconciler.reconcile_feed` and `RewardCoordinator.freeze_scores` again. That path
executes the scorer; there is no age-based exemption for historical campaigns. Rebuilding from
mutable provider evidence alone does not guarantee reproduction of the original economics.
`replay_commitment_block` only reports finalized chain commitment envelopes; it is not a
frozen-score restore or raw-evidence rescore command.

Delete the live legacy username-scoring path only after the **last pre-cutover campaign has
finalized**, with finalized stores and verified backups preserved. That condition alone does
not make arbitrary historical raw-input replay safe: retain a pinned legacy-capable executable,
the original campaign contracts, evidence and immutable map versions for historical rebuilds,
or retain the legacy path in the current executable while such replay remains supported.
The activation date, end of an emission window, or deployment completion is not itself a
deletion criterion. This legacy scoring retention is separate from the retired
`legacy_connection` mining protocol.

## Upgrade and rollback

1. Record the running image digest, package version, finalized cursor and readiness response.
2. Create and verify an online backup.
3. Deploy the reviewed new image against the same persistent volume. Forward-only SQLite
   migrations run before processing starts and reject state created by a newer binary.
4. Confirm readiness, per-miner cursor advancement, no manifest gaps, and stable shadow-vector
   totals.
5. Compare frozen campaign attribution, reward decisions and shadow weights with a second
   independent validator before expanding the canary.

For application rollback, redeploy the recorded image digest. If the newer release applied a schema
that the older binary cannot read, stop the node and restore the pre-upgrade backup into a new state
directory; never run two writers against one SQLite volume. A restored miner whose newer release
already committed a batch is behind its on-chain history, and validators quarantine it until it
runs `resume-history` (see the recovery section above). Run that command with the older release,
because a newer binary would migrate the restored database again.

Rolling back from this release to the 3.0 releases that hard-pinned featured tweets (#119-#140) is
safe except in one case: an active campaign whose pinned featured tweet was disqualified by an edit
adopted after close and that has no other eligible tweet, so its rewards settled at zero. Those
releases wait for that pin's featured evidence and withhold weights for every campaign until the
campaign's emission ends. If such a campaign is active, roll forward instead.

## Incident rules

- X, archive RPC or campaign evidence unavailable: keep the campaign unreconciled and retain the
  previous authoritative state. Do not translate availability into rejection or burn.
- Signature, hash, sequence or historical conflict: quarantine only the affected miner and retain
  its last verified cursor.
- Commitment space exhausted: stop accepting platform work through backpressure; never overwrite
  or skip queued evidence to make room.
- Campaign mutation after a positive reward allocation or frozen-weight replay mismatch: treat as
  a consensus incident, preserve the database and logs, and stop weight submission until the
  incident is resolved. A zero-value campaign mutation is expected: confirm the
  `reopened zero-value campaign with latest contract` log and the next replaceable status update.
