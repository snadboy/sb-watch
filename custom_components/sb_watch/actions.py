"""Staged actions for a rule: notify → notify-then-act → act, with a warn-ahead
delay and the rule's Paused switch as the override.

Notifications REPLACE in place (one per rule, same tag / notification_id) and
are cleared when nothing is active any more. Acting means one
`homeassistant.<turn_off|turn_on|toggle>` call on the entities that just
ENTERED — never on the whole active set again, so a rule can't re-fire on
something the user has since handled.

Every act is awaited and its outcome reported. A failure (a lock that refused, an
action that does not exist) is an alert of its own, on its own tag: the rule's normal
notification is cleared when its window closes, and a failure must outlive that.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from functools import partial

from homeassistant.core import CALLBACK_TYPE, Context, HassJob, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv, entity_registry as er
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.script import Script
from homeassistant.util import dt as dt_util

from .condition import parse_duration

import logging

from .const import CONF_ACT, CONF_ACT_ACTIONS, CONF_ACT_SCRIPT, CONF_ACTION, CONF_NOTIFY_SERVICE, CONF_NOTIFY_URL, CONF_WARN_AHEAD, DOMAIN, EVENT_ACTION

_LOGGER = logging.getLogger(__name__)

from .actions_pure import describe_actions, format_message, scrub  # noqa: E402  (HA-free, shared with the tests)

MAX_PARALLEL_RUNS = 50      # one run per entity: two doors due at the same moment must both be locked


class RuleActions:
    def __init__(self, hass: HomeAssistant, entry_id: str, name: str, options: dict[str, Any]) -> None:
        self.hass = hass
        self.entry_id = entry_id
        self.name = name
        self.mode = options.get(CONF_ACTION) or "none"
        self.notify_service = (options.get(CONF_NOTIFY_SERVICE) or "").strip()
        self.notify_url = (options.get(CONF_NOTIFY_URL) or "").strip()
        self.act = options.get(CONF_ACT) or None
        self.act_script = (options.get(CONF_ACT_SCRIPT) or "").strip() or None
        self.act_actions = list(options.get(CONF_ACT_ACTIONS) or [])   # HA action configs
        self._script = None
        self.last_action_at = None
        self.actions_taken = 0
        self.actions_failed = 0
        self._failures: dict[str, str] = {}            # entity_id -> its line in the failure alert
        self._result_listener = None
        warn = parse_duration(options.get(CONF_WARN_AHEAD))
        self.warn_seconds = warn.seconds if warn else 0.0
        self.paused = False
        self._pending: dict[str, CALLBACK_TYPE] = {}   # entity_id -> cancel of its scheduled act
        self.last_action: dict[str, Any] | None = None

    @property
    def tag(self) -> str:
        return f"sb_watch_{self.entry_id}"

    @property
    def failure_tag(self) -> str:
        return f"{self.tag}_failed"

    @property
    def failures(self) -> dict[str, str]:
        """Entities whose last act failed. Kept with the rule's clocks: after an edit or a restart they
        are tried again (correcting the action is what the edit is for), and success takes the alert away."""
        return dict(self._failures)

    def restore_failures(self, failures: dict[str, str] | None) -> None:
        self._failures = dict(failures or {})

    def set_result_listener(self, cb) -> None:
        """Called when an act has finished, well or badly (the Count sensor shows the outcome)."""
        self._result_listener = cb

    # ---- driven by the runner -------------------------------------------------
    @callback
    def on_change(self, entered: tuple[str, ...], left: tuple[str, ...], active: tuple[str, ...], names: list[str]) -> None:
        for entity_id in left:
            self._cancel(entity_id)
        if self.mode == "none" or self.paused:
            return
        if self.mode == "act":
            if entered:
                self._do_act(list(entered))
            return
        # notify / notify_then_act: the notification mirrors the active set
        if active:
            pending_act = self.act if self.mode == "notify_then_act" else None
            self._notify(format_message(names, len(active), pending_act, self.warn_seconds if pending_act else None), list(active))
        else:
            self._clear()
        if self.mode == "notify_then_act" and self.act:
            for entity_id in entered:
                if entity_id in self._pending:
                    continue
                if self.warn_seconds <= 0:
                    self._do_act([entity_id])
                else:
                    # A plain lambda is not a @callback: HA would run it in the executor
                    # thread, where async_create_task is illegal. HassJob + a partial of a
                    # @callback method keeps it on the event loop.
                    self._pending[entity_id] = async_call_later(
                        self.hass, self.warn_seconds,
                        HassJob(partial(self._act_if_still, entity_id), cancel_on_shutdown=True),
                    )

    def set_active_getter(self, getter) -> None:
        self._active_getter = getter

    @callback
    def _act_if_still(self, entity_id: str, _now=None) -> None:
        self._pending.pop(entity_id, None)
        if self.paused:
            return
        getter = getattr(self, "_active_getter", None)
        if getter is not None and entity_id not in getter():
            return
        self._do_act([entity_id])

    @callback
    def stop(self) -> None:
        for entity_id in list(self._pending):
            self._cancel(entity_id)

    @callback
    def _cancel(self, entity_id: str) -> None:
        cancel = self._pending.pop(entity_id, None)
        if cancel:
            cancel()

    # ---- the two effects ------------------------------------------------------
    @callback
    def _do_act(self, entity_ids: list[str]) -> None:
        """Act once on the entities that just entered, then report how it went."""
        if not self.act or not entity_ids:
            return
        if self.act == "run_script":
            if not self.act_script:
                _LOGGER.warning("SB Watch rule %s: run_script without a script", self.name)
                return
            done, todo = f"ran {self.act_script}", f"run {self.act_script}"
        elif self.act == "run_actions":
            if not self.act_actions:
                _LOGGER.warning("SB Watch rule %s: run_actions without actions", self.name)
                return
            what = describe_actions(self.act_actions)
            done, todo = f"ran {what}", f"run {what}"
        else:
            done = todo = self.act.replace("_", " ")
        self.last_action_at = dt_util.utcnow()
        self.last_action = {"act": self.act, "script": self.act_script, "entity_ids": entity_ids,
                            "at": self.last_action_at.isoformat(timespec="seconds"), "result": "running"}
        self.hass.async_create_task(self._act_and_report(entity_ids, done, todo, self.last_action), f"sb_watch act {self.name}")

    async def _act_and_report(self, entity_ids: list[str], done: str, todo: str, record: dict[str, Any]) -> None:
        """Run it to the end, then say what really happened: the Logbook (on each entity, so the
        state change has a 'why'), the sb_watch_action event, the rule's last-action attributes,
        and an alert when it failed."""
        error = None
        try:
            await self._perform(entity_ids)
        except Exception as err:  # noqa: BLE001 - whatever an action raises is the outcome to report
            error = scrub(str(err) or type(err).__name__, self.act_actions)
            if getattr(err, "translation_key", None) == "add_default_code":     # lock: no code, or the wrong kind
                error += ". Set the code in the rule's action"
        names = {}
        for e in entity_ids:
            st = self.hass.states.get(e)
            names[e] = (st.attributes.get("friendly_name") if st else None) or e
        outcome = {**record, "result": "failed", "error": error} if error else {**record, "result": "ok"}
        if self.last_action is record:            # a later act has not replaced it meanwhile
            self.last_action = outcome            # a NEW dict: HA compares attributes with the old state's
        if error:
            self.actions_failed += 1
            _LOGGER.error("SB Watch rule %s: could not %s for %s: %s", self.name, todo, ", ".join(names.values()), error)
        else:
            self.actions_taken += 1
            _LOGGER.info("SB Watch rule %s: %s → %s", self.name, done, ", ".join(names.values()))
        for e, n in names.items():
            if error:
                message = f"could not {todo} (rule “{self.name}”): {error}"
            else:
                message = f"{done} by rule “{self.name}”" if self.act != "run_script" else f"rule “{self.name}” {done} for {n}"
            self.hass.async_create_task(self.hass.services.async_call("logbook", "log", {
                "name": "SB Watch", "entity_id": e, "domain": "sb_watch", "message": message}, blocking=False))
        self.hass.bus.async_fire(EVENT_ACTION, {"rule": self.name, "entry_id": self.entry_id, "act": self.act, "script": self.act_script,
                                                "entity_ids": entity_ids, "names": list(names.values()), "result": outcome["result"], "error": error})
        if self._result_listener:
            self._result_listener()
        await self._report_failures(names, todo, error)

    async def _perform(self, entity_ids: list[str]) -> None:
        """The act itself; returns when it is finished and raises when it failed."""
        variables = {"entity_id": entity_ids[0], "entity_ids": entity_ids, "rule": self.name}
        if self.act == "run_actions":
            await self._run_actions(variables)
        elif self.act == "run_script":
            # script.<name> waits for the script and passes its error on; script.turn_on only starts it
            entry = er.async_get(self.hass).async_get(self.act_script)
            service = entry.unique_id if entry else self.act_script.split(".", 1)[1]
            await self.hass.services.async_call("script", service, variables, blocking=True)
        else:
            await self.hass.services.async_call("homeassistant", self.act, {"entity_id": entity_ids}, blocking=True)

    async def _run_actions(self, variables: dict[str, Any]) -> None:
        """An HA action list, run like a script step — delays, conditions, choose, anything —
        with entity_id / entity_ids / rule as variables."""
        if self._script is None:
            self._script = Script(self.hass, cv.SCRIPT_SCHEMA(self.act_actions), f"SB Watch: {self.name}", DOMAIN,
                                  script_mode="parallel", max_runs=MAX_PARALLEL_RUNS)
        result = await self._script.async_run(run_variables=variables, context=Context())
        if result is None and not self.hass.is_stopping:
            raise HomeAssistantError(f"not started: {MAX_PARALLEL_RUNS} runs of this rule are still going")

    async def _report_failures(self, names: dict[str, str], todo: str, error: str | None) -> None:
        """One alert per rule, listing what is still wrong. It goes when the act later succeeds."""
        if error is None:
            if not any([self._failures.pop(e, None) for e in names]):
                return
        else:
            getter = getattr(self, "_active_getter", None)
            active = getter() if getter else ()
            self._failures = {e: line for e, line in self._failures.items() if e in active}      # handled since
            at = dt_util.now().strftime("%H:%M")
            self._failures.update({e: f"{n}: could not {todo} at {at}. {error}" for e, n in names.items()})
        if not self._failures:
            self._clear_failure_alert()
            return
        title, message = f"Action failed: {self.name}", "\n".join(self._failures.values())
        if self.notify_service.startswith("notify."):
            domain, service = self.notify_service.split(".", 1)
            url = f"/sb-watch?edit={self.entry_id}"
            try:
                await self.hass.services.async_call(domain, service, {"title": title, "message": message, "data": {
                    "tag": self.failure_tag, "notification_id": self.failure_tag, "clickAction": url, "url": url,
                    "ttl": 0, "priority": "high"}}, blocking=True)       # now, even to a sleeping Android phone
                return
            except Exception as err:  # noqa: BLE001 - the alert must land somewhere
                _LOGGER.error("SB Watch rule %s: %s did not take the failure alert: %s", self.name, self.notify_service, err)
        await self.hass.services.async_call("persistent_notification", "create", {
            "title": title, "message": message, "notification_id": self.failure_tag}, blocking=True)

    @callback
    def _notify(self, message: str, active: list[str] | None = None) -> None:
        if self.notify_service.startswith("notify."):
            domain, service = self.notify_service.split(".", 1)
            # A tap opens something relevant: the configured URL, else the first
            # active entity's more-info (the companion apps understand entityId:…;
            # Android reads clickAction, iOS reads url).
            target = self.notify_url or (f"entityId:{active[0]}" if active else "")
            extra = {"clickAction": target, "url": target} if target else {}
            data = {"title": self.name, "message": message, "data": {"tag": self.tag, "notification_id": self.tag, **extra}}
        else:
            domain, service = "persistent_notification", "create"
            data = {"title": self.name, "message": message, "notification_id": self.tag}
        self.hass.async_create_task(self.hass.services.async_call(domain, service, data, blocking=False))

    @callback
    def clear_notification(self) -> None:
        """Best effort: drop this rule's notifications (used when the rule is deleted)."""
        if self.mode in ("notify", "notify_then_act"):
            self._clear()
        if self.mode in ("act", "notify_then_act"):
            self._clear_failure_alert()

    @callback
    def _clear_failure_alert(self) -> None:
        self._clear(self.failure_tag)
        if self.notify_service:            # it may have fallen back to a persistent notification
            self.hass.async_create_task(self.hass.services.async_call(
                "persistent_notification", "dismiss", {"notification_id": self.failure_tag}, blocking=False))

    @callback
    def _clear(self, tag: str | None = None) -> None:
        tag = tag or self.tag
        if self.notify_service.startswith("notify."):
            domain, service = self.notify_service.split(".", 1)
            data = {"message": "clear_notification", "data": {"tag": tag}}
        else:
            domain, service = "persistent_notification", "dismiss"
            data = {"notification_id": tag}
        self.hass.async_create_task(self.hass.services.async_call(domain, service, data, blocking=False))
