"""Strict raw store decoding prior to migration and validation (local fixtures)."""
import json

import pytest

from hermes_kanban_mcp.events.envelope import make_envelope
from hermes_kanban_mcp.events.store import StoreLoadError, SubscriberStore
from tests.test_vera_audit_regressions import row, subscribe


def writer_fixture(p, version):
    store = SubscriberStore(str(p))
    sub = subscribe(store)
    first, second = [make_envelope("default", row(n)) for n in (1, 2)]
    store.record_board_event("default", first)
    store.record_board_event("default", second)
    store.enqueue(sub.id, first)
    store.mark_delivered(sub.id, first["eventId"], 200)
    store.enqueue(sub.id, second)
    raw = json.loads(p.read_text())
    raw["version"] = version
    p.write_text(json.dumps(raw))
    return sub.id, raw


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("section", ["outbox", "delivered"])
@pytest.mark.parametrize("location", ["top-level", "nested"])
@pytest.mark.parametrize("reverse", [False, True])
def test_duplicate_sections_and_subscription_keys_rejected(tmp_path, version, section, location, reverse):
    p = tmp_path / "s.json"
    sid, data = writer_fixture(p, version)
    control = SubscriberStore(str(p))
    assert control.outbox_pending_count(sid) == 1 and len(control._delivered[sid]) == 1
    # Serialize a synthetic duplicate member on either side of the original.
    # Test both orderings because neither is a valid recovery decision.
    if location == "top-level":
        original = json.dumps(section) + ": " + json.dumps(data[section])
        duplicate = json.dumps(section) + ": {}"
    else:
        original = json.dumps(sid) + ": " + json.dumps(data[section][sid])
        duplicate = json.dumps(sid) + ": []"
        section_text = json.dumps(data[section])
        original_pair = original
        variant = section_text.replace(original_pair,
                                       duplicate + ", " + original_pair if reverse else original_pair + ", " + duplicate,
                                       1)
        raw = json.dumps(data).replace(json.dumps(section) + ": " + section_text,
                                       json.dumps(section) + ": " + variant, 1)
    if location == "top-level":
        raw = json.dumps(data).replace(original,
                                       duplicate + ", " + original if reverse else original + ", " + duplicate, 1)
    p.write_text(raw)
    before = p.read_bytes()
    with pytest.raises(StoreLoadError):
        SubscriberStore(str(p))
    assert p.read_bytes() == before


@pytest.mark.parametrize("version", [1, 2])
def test_escaped_equivalent_member_names_rejected(tmp_path, version):
    p = tmp_path / "s.json"
    _, data = writer_fixture(p, version)
    raw = json.dumps(data).replace('"outbox":', r'"outbox": {}, "\u006futbox":', 1)
    p.write_text(raw)
    before = p.read_bytes()
    with pytest.raises(StoreLoadError):
        SubscriberStore(str(p))
    assert p.read_bytes() == before


@pytest.mark.parametrize("token", ["NaN", "Infinity", "-Infinity", "1e999"])
def test_invalid_numeric_tokens_even_in_unconsumed_fields(tmp_path, token):
    p = tmp_path / "s.json"
    _, data = writer_fixture(p, 2)
    p.write_text(json.dumps(data)[:-1] + ', "fixture_unknown": ' + token + "}")
    before = p.read_bytes()
    with pytest.raises(StoreLoadError):
        SubscriberStore(str(p))
    assert p.read_bytes() == before


@pytest.mark.parametrize("version", [1, 2])
def test_unique_writer_control_reopens_after_normal_mutation(tmp_path, version):
    p = tmp_path / "s.json"
    sid, data = writer_fixture(p, version)
    store = SubscriberStore(str(p))
    assert store._outbox == data["outbox"] and store._delivered == data["delivered"]
    store.record_batch_cursor("default", 3)
    store = SubscriberStore(str(p))
    assert store.board_cursor("default") == 3
    assert store._outbox == data["outbox"] and store._delivered == data["delivered"]


def test_writer_refuses_nonfinite_event_instead_of_replacing_store(tmp_path):
    p = tmp_path / "s.json"
    sid, data = writer_fixture(p, 2)
    store = SubscriberStore(str(p))
    before = p.read_bytes()
    event = make_envelope("default", row(3))
    event["data"]["fixture_unknown"] = float("nan")
    with pytest.raises(ValueError):
        store.enqueue(sid, event)
    assert p.read_bytes() == before and store._outbox == data["outbox"]
