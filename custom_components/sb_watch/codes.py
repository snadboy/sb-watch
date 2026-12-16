"""Which steps of an action list need a code, and whether they have one — for the editor.

HA refuses `lock.lock` without a code on a lock that asks for one (its `code_format`
attribute), unless the lock has a default code in its entity settings. The answer
says which it is. It never contains a code.
"""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.target import TargetSelection, async_extract_referenced_entity_ids

from .actions_pure import code_status, format_hint, step_action, step_code, takes_code, walk_steps


def _targets(hass: HomeAssistant, step: dict[str, Any], source_ids: tuple[str, ...]) -> list[str]:
    """The entities a step acts on. A template ({{ entity_id }}) stands for the rule's own."""
    target = {**(step.get("target") if isinstance(step.get("target"), dict) else {})}
    data = step.get("data") if isinstance(step.get("data"), dict) else {}
    for where in (step, data):                    # the older places for it
        if "entity_id" not in target and where.get("entity_id"):
            target["entity_id"] = where["entity_id"]
    if "{{" in str(target) or isinstance(step.get("target"), str):
        return list(source_ids)
    found = async_extract_referenced_entity_ids(hass, TargetSelection(target))
    return sorted(found.referenced | found.indirectly_referenced)


@callback
def code_steps(hass: HomeAssistant, actions: list[Any], source_ids: tuple[str, ...]) -> list[dict[str, Any]]:
    reg = er.async_get(hass)
    out = []
    for path, step in walk_steps(actions):
        if not takes_code(step):
            continue
        action = step_action(step)
        domain = action.partition(".")[0]
        names, formats, defaults = [], [], []
        for entity_id in _targets(hass, step, source_ids):
            st = hass.states.get(entity_id)
            fmt = st.attributes.get("code_format") if st and entity_id.startswith(f"{domain}.") else None
            if not fmt:
                continue
            if domain == "alarm_control_panel":
                if action != "alarm_control_panel.alarm_disarm" and st.attributes.get("code_arm_required") is False:
                    continue
                fmt = r"^\d+$" if fmt == "number" else None
            entry = reg.async_get(entity_id)
            names.append(st.attributes.get("friendly_name") or entity_id)
            formats.append(fmt)
            defaults.append(bool(entry and (entry.options.get(domain) or {}).get("default_code")))
        if names:
            out.append({"path": list(path), "action": action, "names": names, "status": code_status(step_code(step), formats, defaults),
                        "format": ", ".join(dict.fromkeys(h for f in formats if (h := format_hint(f))))})
    return out
