"""The HA-free half of the actions, so the tests can import it (actions.py imports HA):
the notification's text, and what there is to know about codes in an action list."""

from __future__ import annotations

from collections.abc import Iterator
import re
from typing import Any

MAX_NAMES = 8


def format_message(names: list[str], count: int, pending_act: str | None = None, warn_secs: float | None = None) -> str:
    """One line a phone can show: the first names, how many more, and what will happen."""
    shown = ", ".join(names[:MAX_NAMES])
    more = f" and {count - MAX_NAMES} more" if count > MAX_NAMES else ""
    msg = f"{count} active: {shown}{more}" if count else "Clear"
    if pending_act and warn_secs:
        mins = int(round(warn_secs / 60))
        when = f"{mins} min" if mins >= 1 else f"{int(warn_secs)} s"
        msg += f" — {pending_act.replace('_', ' ')} in {when} unless cleared"
    return msg


# ---- codes (lock.lock's `code`, an alarm panel's) ---------------------------------
# A code is TEXT: 0123 as a number is 123, and nothing can bring the 0 back.

REDACTED = "**REDACTED**"          # what HA's async_redact_data writes
CODE_KEY = "code"
CODE_SERVICES = {
    "lock": ("lock", "unlock", "open"),
    "alarm_control_panel": ("alarm_disarm", "alarm_arm_away", "alarm_arm_home", "alarm_arm_night", "alarm_arm_vacation", "alarm_arm_custom_bypass"),
}
# `action` means something else in here: a notification's buttons, for one
_NOT_STEPS = ("data", "data_template", "service_data", "target", "metadata", "variables")


def walk_steps(node: Any, path: tuple = ()) -> Iterator[tuple[tuple, dict[str, Any]]]:
    """(path, step) for every step of an HA action list that calls an action, however deeply
    nested (choose, if, parallel, repeat, …). Disabled steps never run, so they are skipped."""
    if isinstance(node, dict):
        if node.get("enabled") is False:
            return
        if "." in step_action(node):
            yield path, node
        for key, value in node.items():
            if key not in _NOT_STEPS:
                yield from walk_steps(value, (*path, key))
    elif isinstance(node, (list, tuple)):
        for i, value in enumerate(node):
            yield from walk_steps(value, (*path, i))


def step_action(step: dict[str, Any]) -> str:
    name = step.get("action") or step.get("service")
    return name if isinstance(name, str) else ""


def step_code(step: dict[str, Any]) -> Any:
    """The step's code as it was written (None = none given)."""
    data = step.get("data")
    code = data.get(CODE_KEY) if isinstance(data, dict) else None
    return None if code == "" else code


def takes_code(step: dict[str, Any]) -> bool:
    domain, _, service = step_action(step).partition(".")
    return service in CODE_SERVICES.get(domain, ())


def code_problem(actions: Any) -> str | None:
    """Why this action list cannot be saved: "redacted_code" (an editor read the rule through
    diagnostics, where codes are hidden — saving would overwrite the real one), "bad_code" (a
    number: a leading 0 is already gone), or None."""
    codes = [step_code(s) for _, s in walk_steps(actions)]
    if REDACTED in codes:
        return "redacted_code"
    if any(c is not None and not isinstance(c, str) for c in codes):
        return "bad_code"
    return None


def scrub(text: str, actions: Any) -> str:
    """An error message with the rule's own codes taken out (a validation error can quote the value)."""
    for code in sorted({str(c) for _, s in walk_steps(actions) if (c := step_code(s)) is not None}, key=len, reverse=True):
        text = text.replace(code, "•••")
    return text


def code_status(code: Any, formats: list[str | None], defaults: list[bool]) -> str:
    """What will happen to this step's code at the entities it targets: ok | default | missing |
    number | mismatch. `formats` = each entity's regex (None = any code will do)."""
    if code is None:
        return "default" if all(defaults) else "missing"
    if not isinstance(code, str):
        return "number"
    if "{{" in code or "{%" in code:
        return "ok"                      # a template: only known when it runs
    return "ok" if all(f is None or re.match(f, code) for f in formats) else "mismatch"


def format_hint(regex: str | None) -> str:
    """`^\\d{4,8}$` → "4–8 digits"; what cannot be read is shown as it is."""
    if not regex:
        return ""
    m = re.fullmatch(r"\^?\\d(?:\{(\d+)(?:,(\d+))?\}|\+)\$?", regex)
    if not m:
        return f"matching {regex}"
    lo, hi = m.groups()
    if lo is None:
        return "digits"
    return f"{lo} digits" if hi in (None, lo) else f"{lo}–{hi} digits"


def describe_actions(actions: list[Any]) -> str:
    """One plain call is named ("lock.lock"); anything longer is counted."""
    if len(actions) == 1 and isinstance(actions[0], dict) and step_action(actions[0]):
        return step_action(actions[0])
    return f"{len(actions)} action{'' if len(actions) == 1 else 's'}"
