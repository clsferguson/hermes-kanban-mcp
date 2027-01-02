"""Writer-to-reader migration and composed capacity regressions (synthetic only)."""
from pathlib import Path
import json
import time

import pytest

from hermes_kanban_mcp.events import store as sm
from hermes_kanban_mcp.events.envelope import make_envelope
from hermes_kanban_mcp.events.extension import KanbanEventsExtension
from hermes_kanban_mcp.events.filters import SubscriptionScope
from hermes_kanban_mcp.events.hub import EventHub
from hermes_kanban_mcp.events.store import StoreLoadError, SubscriberStore
from tests.test_vera_audit_regressions import row, subscribe


FIXTURES = Path(__file__).parent / "fixtures" / "legacy_event_store"


@pytest.mark.parametrize("tail", [0, 3, 20])
def test_previous_writer_reset_migration_preserves_state(tmp_path, tail):
    path = tmp_path / "s.json"
    original = (FIXTURES / f"dev1-reset-{tail}.json").read_bytes()
    path.write_bytes(original)
    data = json.loads(original)
    old = data["boards"]["default"]
    assert old["coverage_floor"] == 10 and old["evicted_through"] == 12
    store = SubscriberStore(str(path))
    assert path.read_bytes() == original
    assert store.resume_cursor("default") == tail and store.board_generation("default") == 2
    assert store._boards["default"]["history"] == old["history"]
    assert store._boards["default"]["events"] == old["events"]
    assert store._outbox == data["outbox"] and [s.to_dict() for s in store.list()] == data["subscribers"]
    assert store.replay_coverage("default", tail) == "contiguous"
    if tail:
        assert store.replay_coverage("default", tail-1) == "unknown"
    assert store._boards["default"]["evicted_through"] is None
    hub = EventHub(store, boards=("default",), base_url="http://fixture.test")
    hub.feed_rows("default", [row(tail+1)])
    saved = json.loads(path.read_text())
    assert saved["version"] == sm.STORE_VERSION == 2
    store = SubscriberStore(str(path))
    assert store.resume_cursor("default") == tail+1
    assert store.replay_coverage("default", tail) == "contiguous"
    assert store._boards["default"]["history"] == old["history"]
    for sid, queue in data["outbox"].items():
        assert store._outbox[sid][:len(queue)] == queue


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("value", [-1, "wrong", True])
def test_reset_migration_never_normalizes_bad_types(tmp_path, version, value):
    p = tmp_path / "s.json"
    data = json.loads((FIXTURES / "dev1-reset-0.json").read_bytes())
    data["version"] = version
    data["boards"]["default"]["coverage_floor"] = value
    p.write_text(json.dumps(data))
    original = p.read_bytes()
    with pytest.raises(StoreLoadError):
        SubscriberStore(str(p))
    assert p.read_bytes() == original


def test_v2_known_reset_coverage_is_not_remigrated(tmp_path):
    store = SubscriberStore(str(tmp_path / "s.json"))
    store.initialize_board_cursor("default", 10)
    store.reset_board("default", 0)
    store.record_batch_cursor("default", 15)
    reopened = SubscriberStore(store.path)
    assert reopened.replay_coverage("default", 0) == "contiguous"


def test_v1_no_reset_preserves_known_coverage(tmp_path):
    p = tmp_path / "s.json"
    store = SubscriberStore(str(p))
    store.initialize_board_cursor("default", 0)
    store.record_batch_cursor("default", 15)
    data = json.loads(p.read_text())
    data["version"] = 1
    p.write_text(json.dumps(data))
    reopened = SubscriberStore(str(p))
    assert reopened.replay_coverage("default", 0) == "contiguous"


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("value", [1e20, -1, float("nan"), True])
def test_invalid_proof_expiry_fails_before_serving(tmp_path, version, value):
    p = tmp_path / "s.json"
    store = SubscriberStore(str(p))
    rec = subscribe(store)
    data = json.loads(p.read_text())
    data["version"] = version
    data["verification_cache"][rec.verification_key()] = value
    p.write_text(json.dumps(data))
    original = p.read_bytes()
    with pytest.raises(StoreLoadError):
        SubscriberStore(str(p))
    assert p.read_bytes() == original


@pytest.mark.parametrize("expiry_source", ["cached", "persisted", "expired"])
def test_proof_wire_domain_and_diagnostics(tmp_path, expiry_source):
    store = SubscriberStore(str(tmp_path / "s.json"))
    rec = subscribe(store)
    if expiry_source == "cached":
        store.set_verification(rec.verification_key(), sm.MAX_WIRE_EPOCH)
    elif expiry_source == "persisted":
        rec.verified = True
        rec.verified_until = sm.MAX_WIRE_EPOCH
        store.save()
    else:
        store.set_verification(rec.verification_key(), time.time()-1)
    store = SubscriberStore(store.path)
    ext = KanbanEventsExtension(EventHub(store, boards=("default",), base_url="http://fixture.test"))
    result = ext._diagnostics()["subscriptions"][0]
    assert result["verificationEffective"] == (expiry_source != "expired")
    assert result["verificationEffectiveUntil"] == (None if expiry_source == "expired" else "9999-12-31T23:59:59Z")


@pytest.mark.parametrize("mixed", [False, True])
def test_terminal_only_and_mixed_shared_pressure(tmp_path, monkeypatch, mixed):
    monkeypatch.setattr(sm, "GLOBAL_OUTBOX_MAX", 1)
    store = SubscriberStore(str(tmp_path / "s.json"))
    chosen, other = subscribe(store, "chosen"), subscribe(store, "other")
    first = make_envelope("default", row(1))
    second = make_envelope("default", row(2))
    store.initialize_board_cursor("default", 0)
    store.record_board_event("default", first)
    assert store.enqueue(chosen.id, first)
    store.drop(chosen.id, first["eventId"], 503)
    if mixed:
        store.record_board_event("default", second)
    assert store.enqueue(other.id, first)
    store = SubscriberStore(store.path)
    ext = KanbanEventsExtension(EventHub(store, boards=("default",), base_url="http://fixture.test"))
    chosen = store.get(chosen.id)
    paused = ext._replay_retained(chosen, ("default", 0))
    assert paused["unrecoverable"] == 1 and paused["remaining"] == 1+int(mixed)
    assert bool(paused.get("sharedCapacityBlocked")) == mixed
    assert not paused.get("terminalCapacityBlocked")
    store.mark_delivered(other.id, first["eventId"], 200)
    retried = ext._replay_retained(chosen, ("default", 0))
    assert not retried.get("sharedCapacityBlocked")
    assert retried["queued"] == int(mixed) and retried["remaining"] == 1
    assert retried["unrecoverable"] == 1 and not retried["complete"]


def test_v2_missing_receipt_section_is_not_a_legacy_migration(tmp_path):
    p = tmp_path / "s.json"
    store = SubscriberStore(str(p))
    store.initialize_board_cursor("default", 0)
    data = json.loads(p.read_text())
    del data["delivered"]
    p.write_text(json.dumps(data))
    before = p.read_bytes()
    with pytest.raises(StoreLoadError):
        SubscriberStore(str(p))
    assert p.read_bytes() == before


def test_writer_rejects_unrepresentable_proof_before_saving(tmp_path):
    p = tmp_path / "s.json"
    store = SubscriberStore(str(p))
    rec = subscribe(store)
    original = p.read_bytes()
    with pytest.raises(ValueError, match="invalid endpoint verification expiry"):
        store.set_verification(rec.verification_key(), 1e20)
    assert p.read_bytes() == original
