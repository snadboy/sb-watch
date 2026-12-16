"""Codes in action lists — plain python3, no HA."""

from __future__ import annotations

import importlib
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_pkg = types.ModuleType("sb_watch_pure")
_pkg.__path__ = [str(ROOT / "custom_components" / "sb_watch")]
sys.modules.setdefault("sb_watch_pure", _pkg)
a = importlib.import_module("sb_watch_pure.actions_pure")

YALE = r"^\d{4,8}$"


def lock(code=None, **extra):
    return {"action": "lock.lock", "target": {"entity_id": "lock.front"}, "data": {} if code is None else {"code": code}, **extra}


def test_walk_finds_nested_steps_and_only_steps():
    acts = [{"if": [], "then": [lock("0123")], "else": [{"choose": [{"conditions": [], "sequence": [lock()]}]}]},
            {"action": "notify.phone", "data": {"data": {"actions": [{"action": "lock.lock", "title": "a button, not a step"}]}}},
            lock(enabled=False), {"service": "lock.unlock"}, {"delay": 5}]
    assert [(p, a.step_action(s)) for p, s in a.walk_steps(acts)] == [
        ((0, "then", 0), "lock.lock"), ((0, "else", 0, "choose", 0, "sequence", 0), "lock.lock"), ((1,), "notify.phone"), ((3,), "lock.unlock")]


def test_a_code_is_text():
    assert a.code_problem([lock("0123")]) is None
    assert a.code_problem([lock()]) is None and a.code_problem(None) is None
    assert a.code_problem([lock(123)]) == "bad_code", "0123 in YAML without quotes"
    assert a.code_problem([{"parallel": [lock(1234)]}]) == "bad_code"
    assert a.code_problem([lock(a.REDACTED)]) == "redacted_code"


def test_code_status():
    st = a.code_status
    assert st(None, [YALE], [False]) == "missing"
    assert st(None, [YALE], [True]) == "default"
    assert st(None, [YALE, YALE], [True, False]) == "missing", "every lock needs one"
    assert st("0123", [YALE], [False]) == "ok"
    assert st("123", [YALE], [True]) == "mismatch", "a code that is given is used, not the default"
    assert st(1234, [YALE], [False]) == "number"
    assert st("{{ states('input_text.pin') }}", [YALE], [False]) == "ok"
    assert st("abc", [None], [False]) == "ok"


def test_format_hint():
    assert a.format_hint(YALE) == "4–8 digits"
    assert a.format_hint(r"^\d{4}$") == "4 digits"
    assert a.format_hint(r"^\d+$") == "digits"
    assert a.format_hint("^[A-F]+$") == "matching ^[A-F]+$"
    assert a.format_hint(None) == ""


def test_scrub_and_describe():
    assert a.scrub("expected str, got 0123 for code", [lock("0123")]) == "expected str, got ••• for code"
    assert a.scrub("got 1234", [lock(1234)]) == "got •••"
    assert a.scrub("nothing to hide", None) == "nothing to hide"
    assert a.describe_actions([lock()]) == "lock.lock"
    assert a.describe_actions([lock(), lock()]) == "2 actions"
    assert a.describe_actions([{"delay": 5}]) == "1 action"


def test_a_failed_act_is_tried_again_after_a_restore():
    from datetime import datetime, timedelta, timezone
    rule = importlib.import_module("sb_watch_pure.rule")
    t0 = datetime(2026, 12, 16, 23, 0, tzinfo=timezone.utc)
    clauses = rule.build_clauses({"entities": ["lock.front", "lock.back"], "triggers": [{"kind": "state", "value": "unlocked", "for": "10m"}]})
    key = clauses[0].key
    old = rule.RuleEngine(clauses)
    old.apply({key: ("lock.back", "lock.front")}, t0, {})
    assert old.apply({key: ("lock.back", "lock.front")}, t0 + timedelta(minutes=11), {})[0] == ("lock.back", "lock.front")
    new = rule.RuleEngine(clauses)
    new.restore(old.snapshot(exclude_active={"lock.front": "refused"}), datetime.fromisoformat)
    entered, left = new.apply({key: ("lock.back", "lock.front")}, t0 + timedelta(minutes=12), {})
    assert entered == ("lock.front",) and left == (), "at once: its clock was kept"


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("  ok  ", name)
    print("code tests pass")
