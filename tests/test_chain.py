"""Unit tests for the narrow Bittensor v11 chain adapter."""

import asyncio
from copy import deepcopy
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import bittensor as bt
import pytest

from bitcast_x.chain import BittensorChain
from bitcast_x.errors import ChainOperationError, ProtocolError
from bitcast_x.protocol import CommitmentEnvelope, CommitmentPosition
from commitment_fixture import (
    INCIDENT_EXTRINSIC_INDEX,
    INCIDENT_HOTKEY,
    INCIDENT_PAYLOAD_HEX,
    FixtureClient,
    load_duplicate_commitment_fixture,
)


async def test_validator_permit_snapshot_is_single_flight_and_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 100.0
    monkeypatch.setattr("bitcast_x.chain.time.monotonic", lambda: now)
    graph = object()
    fetch = AsyncMock(return_value=graph)
    chain = BittensorChain(SimpleNamespace(subnets=SimpleNamespace(metagraph=fetch)), netuid=93)
    snapshots = await asyncio.gather(*(chain.validator_metagraph() for _ in range(20)))
    assert all(snapshot is graph for snapshot in snapshots)
    fetch.assert_awaited_once_with(netuid=93)
    now += 13
    fetch.side_effect = RuntimeError("RPC unavailable")
    with pytest.raises(RuntimeError, match="RPC unavailable"):
        await chain.validator_metagraph()
    assert await chain.validator_metagraph() is None
    assert fetch.await_count == 2
    now += 13
    fetch.side_effect = None
    assert await chain.validator_metagraph() is graph
    assert fetch.await_count == 3


class FakeClient:
    """Capture generated calls without pretending to be a real chain."""

    def __init__(self, result: Any) -> None:
        self.result = result
        self.submitted: tuple[Any, Any, dict[str, Any]] | None = None
        self.executed: tuple[Any, Any, dict[str, Any]] | None = None
        self.queried: tuple[Any, list[int]] | None = None

    async def submit_call(self, call: Any, wallet: Any, **kwargs: Any) -> Any:
        self.submitted = (call, wallet, kwargs)
        return self.result

    async def execute(self, intent: Any, wallet: Any, **kwargs: Any) -> Any:
        self.executed = (intent, wallet, kwargs)
        return self.result

    async def query(self, storage: Any, params: list[int]) -> Any:
        self.queried = (storage, params)
        return self.result


async def test_submit_commitment_uses_v11_raw_call_and_hotkey() -> None:
    client = FakeClient(SimpleNamespace(success=True))
    chain = BittensorChain(client, netuid=93)
    envelope = CommitmentEnvelope(sequence=7, event_count=3, batch_hash=b"x" * 32)
    wallet = object()

    await chain.submit_commitment(wallet, envelope)

    assert client.submitted is not None
    call, submitted_wallet, options = client.submitted
    assert submitted_wallet is wallet
    assert call.module == "Commitments"
    assert call.function == "set_commitment"
    assert call.params == {
        "netuid": 93,
        "info": {"fields": [{"Raw45": envelope.encode()}]},
    }
    assert options == {
        "signer": "hotkey",
        "wait_for_inclusion": True,
        "wait_for_finalization": True,
    }


async def test_submit_commitment_exposes_structured_chain_failure() -> None:
    result = SimpleNamespace(
        success=False,
        message="not registered",
        error=SimpleNamespace(code="account_not_allowed_commit"),
    )
    chain = BittensorChain(FakeClient(result), netuid=93)
    envelope = CommitmentEnvelope(sequence=1, event_count=1, batch_hash=b"x" * 32)

    with pytest.raises(ChainOperationError, match="account_not_allowed_commit"):
        await chain.submit_commitment(object(), envelope)


async def test_set_weights_uses_v11_conforming_intent_and_mechanism() -> None:
    client = FakeClient(SimpleNamespace(success=True))
    chain = BittensorChain(client, netuid=93, mechanism_id=1)
    wallet = object()

    await chain.set_weights(wallet, {0: 0.0, 7: 0.25, 9: 0.75}, version_key=3)

    assert client.executed is not None
    intent, submitted_wallet, options = client.executed
    assert submitted_wallet is wallet
    assert intent.netuid == 93
    assert intent.mechid == 1
    assert intent.version_key == 3
    assert intent.uids == [0, 7, 9]
    assert intent.weights == [0.0, 0.25, 0.75]
    assert options == {"wait_for_inclusion": True, "wait_for_finalization": True}


class SequencedExecuteClient(FakeClient):
    def __init__(self, results: list[Any]) -> None:
        super().__init__(results[-1])
        self.results = iter(results)
        self.execute_count = 0

    async def execute(self, intent: Any, wallet: Any, **kwargs: Any) -> Any:
        self.executed = (intent, wallet, kwargs)
        self.execute_count += 1
        return next(self.results)


def stale_nonce_result() -> SimpleNamespace:
    return SimpleNamespace(
        success=False,
        message=(
            "The extrinsic nonce is below the account's on-chain nonce "
            "(already used or superseded). Rebuild and resign with a fresh nonce."
        ),
        error=SimpleNamespace(code="EXPIRED"),
    )


@pytest.mark.parametrize(
    ("results", "error", "attempts", "sleeps"),
    [
        pytest.param(
            [stale_nonce_result(), SimpleNamespace(success=True)],
            None,
            2,
            1,
            id="stale-nonce-rebuilt",
        ),
        pytest.param(
            [
                SimpleNamespace(
                    success=False,
                    message="Transaction expired before inclusion",
                    error=SimpleNamespace(code="EXPIRED"),
                )
            ],
            "Transaction expired",
            1,
            0,
            id="other-expiry-not-retried",
        ),
        pytest.param(
            [stale_nonce_result() for _ in range(3)],
            "nonce is below",
            3,
            2,
            id="stale-nonce-retries-bounded",
        ),
    ],
)
async def test_set_weights_rebuilds_only_bounded_stale_nonce_failures(
    monkeypatch: pytest.MonkeyPatch,
    results: list[Any],
    error: str | None,
    attempts: int,
    sleeps: int,
) -> None:
    sleep = AsyncMock()
    monkeypatch.setattr("bitcast_x.chain.asyncio.sleep", sleep)
    client = SequencedExecuteClient(results)
    chain = BittensorChain(client, netuid=93, mechanism_id=1)

    if error is None:
        assert (await chain.set_weights(object(), {0: 1.0}, version_key=3)).success is True
    else:
        with pytest.raises(ChainOperationError, match=error):
            await chain.set_weights(object(), {0: 1.0}, version_key=3)

    assert client.execute_count == attempts
    assert sleep.await_count == sleeps


async def test_last_weight_update_reads_mechanism_specific_storage() -> None:
    client = FakeClient([0, 0, 123])
    chain = BittensorChain(client, netuid=93, mechanism_id=1)
    assert await chain.last_weight_update(2) == 123
    assert client.queried is not None
    assert client.queried[1] == [4096 + 93]


async def test_last_weight_update_fails_closed_on_missing_uid() -> None:
    chain = BittensorChain(FakeClient([0]), netuid=93, mechanism_id=1)
    with pytest.raises(ChainOperationError, match="last-update storage"):
        await chain.last_weight_update(2)


class QualificationClient:
    """Expose one historical owner-lock and aggregate miner-hotkey stake snapshot."""

    def __init__(self, *, lock: dict[str, str] | None) -> None:
        self.neurons = self
        self.locks = self
        self.lock = lock
        self.at_block: int | None = None
        self.stake_query: tuple[Any, list[Any]] | None = None

    async def at(self, block: int) -> "QualificationClient":
        self.at_block = block
        return self

    async def hotkey_owner(self, _hotkey: str) -> str:
        return "coldkey"

    async def query(self, item: Any, params: list[Any]) -> int:
        self.stake_query = (item, params)
        return 15_000_000_000_000

    async def coldkey_lock(self, _coldkey: str, _netuid: int) -> dict[str, str] | None:
        return self.lock

    async def runtime(self, _api: Any, _params: list[Any]) -> dict[str, Any]:
        return {"conviction": {"bits": 15_000_000_000_000 << 64}}


async def test_qualification_reads_aggregate_hotkey_stake_at_historical_block() -> None:
    client = QualificationClient(lock={"hotkey": "owner"})
    chain = BittensorChain(client, netuid=93)

    inputs = await chain.miner_qualification_inputs("miner", block=123, include_self_stake=True)

    assert inputs == ("coldkey", "owner", 15_000_000_000_000, 15_000_000_000_000)
    assert client.at_block == 123
    assert client.stake_query == (
        bt.storage.SubtensorModule.TotalHotkeyAlpha,
        ["miner", 93],
    )


async def test_qualification_still_reads_hotkey_stake_without_a_lock() -> None:
    client = QualificationClient(lock=None)
    chain = BittensorChain(client, netuid=93)

    inputs = await chain.miner_qualification_inputs("miner", block=123, include_self_stake=True)

    assert inputs == ("coldkey", None, 0, 15_000_000_000_000)


async def test_lock_only_qualification_skips_unused_hotkey_stake_read() -> None:
    client = QualificationClient(lock={"hotkey": "owner"})
    chain = BittensorChain(client, netuid=93)

    inputs = await chain.miner_qualification_inputs("miner", block=123)

    assert inputs == ("coldkey", "owner", 15_000_000_000_000, 0)
    assert client.stake_query is None


async def test_identical_successful_overwrite_resolves_last_public_block_position() -> None:
    fixture = load_duplicate_commitment_fixture()
    chain = BittensorChain(FixtureClient(fixture), netuid=fixture["netuid"])

    observations = await chain.commitments_in_block(fixture["block"])

    matching = [item for item in observations if item.hotkey == INCIDENT_HOTKEY]
    assert len(matching) == 1
    assert matching[0].extrinsic_index == INCIDENT_EXTRINSIC_INDEX
    assert matching[0].envelope.encode().hex() == INCIDENT_PAYLOAD_HEX
    positioned = await chain.commitment_at_position(
        INCIDENT_HOTKEY,
        CommitmentPosition(block=fixture["block"], extrinsic_index=INCIDENT_EXTRINSIC_INDEX),
    )
    assert positioned == matching[0]
    with pytest.raises(ProtocolError, match="claimed position"):
        await chain.commitment_at_position(
            INCIDENT_HOTKEY,
            CommitmentPosition(block=fixture["block"], extrinsic_index=10),
        )


def _system_event(fixture: dict[str, Any], index: int) -> dict[str, Any]:
    return next(
        event
        for event in fixture["events"]
        if event.get("extrinsic_idx") == index
        and event.get("module_id") == "System"
        and event.get("event_id") in {"ExtrinsicSuccess", "ExtrinsicFailed"}
    )


def _mark_failed(event: dict[str, Any]) -> None:
    event["event_id"] = "ExtrinsicFailed"
    event["event"]["event_id"] = "ExtrinsicFailed"


def _remove_system_event(fixture: dict[str, Any], index: int) -> None:
    fixture["events"] = [
        event
        for event in fixture["events"]
        if not (event.get("extrinsic_idx") == index and event.get("module_id") == "System")
    ]


@pytest.mark.parametrize("duplicate_failed", [True, False])
async def test_only_successful_duplicate_payloads_are_compared(duplicate_failed: bool) -> None:
    fixture = load_duplicate_commitment_fixture()
    fixture["extrinsics"][10]["call"]["call_args"][1]["value"]["fields"] = [{"Raw1": "0xff"}]
    if duplicate_failed:
        _mark_failed(_system_event(fixture, 10))
    chain = BittensorChain(FixtureClient(fixture), netuid=fixture["netuid"])

    if duplicate_failed:
        observations = await chain.commitments_in_block(fixture["block"])
        assert [(item.hotkey, item.extrinsic_index) for item in observations] == [
            (INCIDENT_HOTKEY, INCIDENT_EXTRINSIC_INDEX)
        ]
    else:
        with pytest.raises(ChainOperationError, match="successful commitments conflict"):
            await chain.commitments_in_block(fixture["block"])


@pytest.mark.parametrize("malformed", [False, True])
async def test_missing_or_malformed_dispatch_evidence_is_rejected(malformed: bool) -> None:
    fixture = load_duplicate_commitment_fixture()
    event = _system_event(fixture, 10)
    if malformed:
        event["extrinsic_idx"] = "not-an-index"
    else:
        _remove_system_event(fixture, 10)
    chain = BittensorChain(FixtureClient(fixture), netuid=fixture["netuid"])

    with pytest.raises(ChainOperationError, match="dispatch outcome is unavailable"):
        await chain.commitments_in_block(fixture["block"])


async def test_contradictory_flat_and_nested_event_identity_is_rejected() -> None:
    fixture = load_duplicate_commitment_fixture()
    event = _system_event(fixture, 10)
    event["event"]["event_id"] = "ExtrinsicFailed"
    chain = BittensorChain(FixtureClient(fixture), netuid=fixture["netuid"])

    with pytest.raises(ChainOperationError, match="event identity is contradictory"):
        await chain.commitments_in_block(fixture["block"])


@pytest.mark.parametrize("mismatch", ["block", "bytes"])
async def test_pinned_storage_mismatch_is_rejected(mismatch: str) -> None:
    fixture = load_duplicate_commitment_fixture()
    stored = fixture["storage"]
    if mismatch == "block":
        stored["block"] = fixture["block"] - 1
    else:
        stored["fields"] = [{"Raw1": "0xff"}]
    chain = BittensorChain(FixtureClient(fixture), netuid=fixture["netuid"])

    with pytest.raises(ChainOperationError, match=f"storage {mismatch} mismatch"):
        await chain.commitments_in_block(fixture["block"])


@pytest.mark.parametrize(
    ("dispatch", "observed"),
    [
        pytest.param("success", [(INCIDENT_HOTKEY, INCIDENT_EXTRINSIC_INDEX)], id="success"),
        pytest.param("failed", [], id="failed"),
        pytest.param("contradictory", None, id="contradictory"),
    ],
)
async def test_lone_commitment_call_is_observed_only_after_unambiguous_success(
    dispatch: str, observed: list[tuple[str, int]] | None
) -> None:
    fixture = load_duplicate_commitment_fixture()
    fixture["extrinsics"][10] = {"call": {"call_module": "Timestamp", "call_function": "set"}}
    _remove_system_event(fixture, 10)
    if dispatch == "failed":
        _mark_failed(_system_event(fixture, 11))
    elif dispatch == "contradictory":
        failed = deepcopy(_system_event(fixture, 11))
        _mark_failed(failed)
        fixture["events"].append(failed)
    chain = BittensorChain(FixtureClient(fixture), netuid=fixture["netuid"])

    if observed is None:
        with pytest.raises(ChainOperationError, match="dispatch outcome is contradictory"):
            await chain.commitments_in_block(fixture["block"])
    else:
        observations = await chain.commitments_in_block(fixture["block"])
        assert [(item.hotkey, item.extrinsic_index) for item in observations] == observed


@pytest.mark.parametrize(
    ("unrelated_hotkey", "unrelated_netuid"),
    [
        ("5GBjoKMB44CHcTeYhbpk2TNM9pG1G1rfs9TeSMCgxS6R9KUU", 93),
        (INCIDENT_HOTKEY, 123),
    ],
)
async def test_claimed_position_ignores_synthetic_unrelated_calls(
    unrelated_hotkey: str, unrelated_netuid: int
) -> None:
    fixture = load_duplicate_commitment_fixture()
    fixture["extrinsics"][9] = {
        "address": unrelated_hotkey,
        "call": {
            "call_module": "Commitments",
            "call_function": "set_commitment",
            "call_args": [
                {"name": "netuid", "value": unrelated_netuid},
                {"name": "info", "value": {"fields": [{"Raw1": "0xff"}]}},
            ],
        },
    }
    chain = BittensorChain(FixtureClient(fixture), netuid=fixture["netuid"])

    observation = await chain.commitment_at_position(
        INCIDENT_HOTKEY,
        CommitmentPosition(block=fixture["block"], extrinsic_index=INCIDENT_EXTRINSIC_INDEX),
    )

    assert observation.hotkey == INCIDENT_HOTKEY
    assert observation.extrinsic_index == INCIDENT_EXTRINSIC_INDEX


async def test_unregistered_commitment_signer_is_ignored_at_finalized_block() -> None:
    fixture = load_duplicate_commitment_fixture()
    fixture["hotkey"] = "5E2FKe891uQ7Y1xQ1PLjU7WAouhkxbdJhmovEapJ2cUQv5oA"
    chain = BittensorChain(FixtureClient(fixture), netuid=fixture["netuid"])

    assert await chain.commitments_in_block(fixture["block"]) == []
    with pytest.raises(ProtocolError, match="claimed position"):
        await chain.commitment_at_position(
            INCIDENT_HOTKEY,
            CommitmentPosition(block=fixture["block"], extrinsic_index=INCIDENT_EXTRINSIC_INDEX),
        )


class EmissionClient:
    """Expose one historical subnet pool, mechanism split and subnet emission split."""

    def __init__(self, dynamic: dict[str, Any], split: list[int], weights: Any = None) -> None:
        self.subnets = self
        self.dynamic = dynamic
        self.split = split
        self.weights = SN93_EMISSION_WEIGHTS if weights is None else weights
        self.at_block: int | None = None

    async def at(self, block: int) -> "EmissionClient":
        self.at_block = block
        return self

    async def runtime(self, _api: Any, params: list[Any]) -> dict[str, Any]:
        assert params == [93]
        return self.dynamic

    async def mechanism_emission_split(self, *, netuid: int) -> list[int]:
        assert netuid == 93
        return self.split

    async def query(self, item: tuple[str, str], params: list[Any]) -> Any:
        assert tuple(item) == ("SubtensorModule", "SubnetEmissionWeights")
        assert params == [93]
        return self.weights


# SN93's SubnetEmissionWeights since block 9,607,465: owner 18%, validator 41%, miner 40.70%,
# with 0.15% gamma each to SN53 and SN117 making up the rest of u64::MAX.
SN93_EMISSION_WEIGHTS = [0, 0, 3320329489486196244, 7563207292111677685, 7507867059890549032]


SN93_POOL = {
    "alpha_out_emission": 1_000_000_000,
    "alpha_in": 1_272_170_755_675_928,
    "tao_in": 24_429_192_461_556,
    # SubnetMovingPrice as the runtime returns it: I96F32 bits.
    "moving_price": {"bits": 82_305_291},
}


async def test_miner_emission_pricing_reads_moving_price_and_mechanism_share_at_block() -> None:
    client = EmissionClient(SN93_POOL, [1311, 64224])
    chain = BittensorChain(client, netuid=93, mechanism_id=1)

    daily_alpha, alpha_price_tao = await chain.miner_emission_pricing(block=9_266_414)

    assert client.at_block == 9_266_414
    # 7200 blocks x 1 alpha x the on-chain 40.70% miner slot x mechanism 1's 98% split.
    assert daily_alpha == pytest.approx(7200 * 0.4070022888532845 * 64224 / 65535)
    # The moving average (82_305_291 / 2**32), not the pool's spot tao_in / alpha_in.
    assert alpha_price_tao == pytest.approx(0.01916319, rel=1e-6)
    assert alpha_price_tao != pytest.approx(SN93_POOL["tao_in"] / SN93_POOL["alpha_in"], rel=1e-6)


async def test_miner_emission_pricing_follows_owner_changes_to_the_miner_slot() -> None:
    # Before any gamma share SN93 ran owner 18% / validator 41% / miner 41% (41.00023% exactly).
    before = [0, 0, 3320329489486196244, 7563207292111677685, 7563207292111677686]
    old = BittensorChain(
        EmissionClient(SN93_POOL, [1311, 64224], before), netuid=93, mechanism_id=1
    )
    now = BittensorChain(EmissionClient(SN93_POOL, [1311, 64224]), netuid=93, mechanism_id=1)

    full, _ = await old.miner_emission_pricing(block=1)
    reduced, _ = await now.miner_emission_pricing(block=2)

    assert full == pytest.approx(7200 * (7563207292111677686 / (2**64 - 1)) * 64224 / 65535)
    assert reduced / full == pytest.approx(7507867059890549032 / 7563207292111677686)


@pytest.mark.parametrize(
    ("dynamic", "split", "weights"),
    [
        ({**SN93_POOL, "moving_price": {"bits": 0}}, [1311, 64224], None),
        (
            {key: value for key, value in SN93_POOL.items() if key != "moving_price"},
            [1311, 64224],
            None,
        ),
        ({**SN93_POOL, "alpha_out_emission": 0}, [1311, 64224], None),
        (SN93_POOL, [65535], None),
        (SN93_POOL, [65535, 0], None),
        (SN93_POOL, [1311, 64224], [0, 0, 0, 0]),
        (SN93_POOL, [1311, 64224], [0, 0, 3320329489486196244, 2**64 - 1 - 3320329489486196244, 0]),
        (SN93_POOL, [1311, 64224], "unavailable"),
    ],
)
async def test_miner_emission_pricing_fails_closed_on_unusable_inputs(
    dynamic: dict[str, Any], split: list[int], weights: Any
) -> None:
    chain = BittensorChain(EmissionClient(dynamic, split, weights), netuid=93, mechanism_id=1)

    with pytest.raises(ChainOperationError, match="emission inputs"):
        await chain.miner_emission_pricing(block=1)
