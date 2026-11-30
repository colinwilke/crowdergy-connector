"""Command dispatch + hold-enforcement for the Crowdergy coordinator.

Extracted from coordinator.py (#50 god-file split): every `_apply_*`
handler, the SSE `_handle_ws_message` dispatch, the charge-mode and
entity-control hold loops, and their state-match helpers live here as a
mixin. `CrowdergyCoordinator` inherits it, so `self` is the coordinator
at runtime — methods are unchanged and stay testable against a
coordinator instance (`test_hold_loops_and_eviction.py`).
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

# aiohttp + aiohttp_client raus seit FEAT-5 Phase B —
# Stream-Reader nutzt sie drüben in sse_client.py.
import httpx

from .const import (
    ALWAYS_SETPOINT_REFRESH_S,
    CHARGE_MODE_HOLD_INITIAL_DELAY,
    CHARGE_MODE_HOLD_INTERVAL,
    CHARGE_MODE_HOLD_MAX_BACKOFF,
    COMMAND_LEASE_TTL_S,
    CONF_BATTERY_SETPOINT_INVERT_SIGN,
    CONF_CHARGE_MODE_VALUE_LOCK,
    CONF_CHARGE_MODE_VALUE_SOLAR,
    CONF_DEVICE_ID,
    CONF_DEVICE_TYPE,
    CONF_DEVICES,
    CONF_ENTITY_BATTERY_MODE,
    CONF_ENTITY_BATTERY_POWER_SETPOINT,
    CONF_ENTITY_CHARGE_MODE,
    CONF_ENTITY_CONTROL,
    CONF_ENTITY_CONTROL_ECO,
    CONF_ENTITY_CONTROL_HOLD,
    CONF_ENTITY_COOL_CONTROL,
    CONF_ENTITY_WALLBOX_CHARGE_CURRENT,
    CONF_ENTITY_WALLBOX_PHASE_MODE,
    CONF_VALUE_BATTERY_MODE_ACTIVE,
    CONF_VALUE_BATTERY_MODE_PASSIVE,
    CONF_VALUE_COOL_OFF,
    CONF_VALUE_COOL_ON,
    CONF_VALUE_OFF,
    CONF_VALUE_ON,
    CONF_VALUE_WALLBOX_PHASE_1,
    CONF_VALUE_WALLBOX_PHASE_3,
    ECO_SETPOINT_TYPES,
    ENTITY_CONTROL_HOLD_AUTO,
    ENTITY_CONTROL_HOLD_NEVER,
    HOLD_INITIAL_DELAY,
    HOLD_POLL_INTERVAL,
    HOLD_REWRITE_MAX_BACKOFF,
    LOCAL_OVERRIDE_GRACE_S,
    LOCAL_OVERRIDE_HOLD_S,
    OPT_CONSENT_REMOTE_CONTROL,
    SSE_STALE_THRESHOLD_S,
    WRITE_BREAKER_MAX_PER_HOUR,
    WRITE_BUDGET_CHANGES_PER_DAY,
    is_temperature_control,
    temperature_control_value,
)
from .preset_spec import PRESET_VALUE_SLOTS

_BERLIN = ZoneInfo("Europe/Berlin")

# Kanäle der Schreibzähler (`write_counts`-Telemetrie): Rollenname des
# geschriebenen Slots, nie eine Entity-ID. Form ^[a-z][a-z0-9_]{0,31}$,
# höchstens 16 je Gerät; `starts`/`current_changes` sind reserviert.
WRITE_CHANNEL_CONTROL = "control"
WRITE_CHANNEL_COOL_CONTROL = "cool_control"
WRITE_CHANNEL_ECO = "eco"
WRITE_CHANNEL_CHARGE_MODE = "charge_mode"
WRITE_CHANNEL_CHARGE_CURRENT = "charge_current"
WRITE_CHANNEL_CHARGE_PHASES = "charge_phases"
WRITE_CHANNEL_BATTERY_MODE = "battery_mode"
WRITE_CHANNEL_BATTERY_SETPOINT = "battery_setpoint"
# Teilmengen von `battery_setpoint`: Schreibzugriffe, die ein lokaler
# Regler ausgelöst hat (Nachregeln zwischen zwei Solver-Ticks). Der Rest
# von `battery_setpoint` sind Solver-Kommandos.
WRITE_CHANNEL_BATTERY_SETPOINT_PV_FOLLOW = "battery_setpoint_pv_follow"
WRITE_CHANNEL_BATTERY_SETPOINT_LOAD_FOLLOW = "battery_setpoint_load_follow"
BATTERY_SETPOINT_REGULATOR_CHANNELS: dict[str, str] = {
    "pv_follow": WRITE_CHANNEL_BATTERY_SETPOINT_PV_FOLLOW,
    "load_follow": WRITE_CHANNEL_BATTERY_SETPOINT_LOAD_FOLLOW,
}
# Kanäle mit Tagesbudget (Wertwechsel je Gerät und Berlin-Tag). Die
# Wechsel stehen im Schreibzähler unter `<kanal>_changes`.
WRITE_BUDGET_CHANNELS: tuple[str, ...] = (
    WRITE_CHANNEL_CONTROL,
    WRITE_CHANNEL_COOL_CONTROL,
    WRITE_CHANNEL_ECO,
    WRITE_CHANNEL_CHARGE_MODE,
    WRITE_CHANNEL_BATTERY_MODE,
)
WRITE_CHANGES_SUFFIX = "_changes"
# Sperrende Kanäle: `<kanal>_paused` steht auf 1, sobald der Kanal heute
# in den sicheren Zustand gegangen ist und bis Mitternacht pausiert.
WRITE_BUDGET_LOCKING_CHANNELS: tuple[str, ...] = (
    WRITE_CHANNEL_CHARGE_MODE,
    WRITE_CHANNEL_BATTERY_MODE,
)
WRITE_PAUSED_SUFFIX = "_paused"
WRITE_CHANNELS: tuple[str, ...] = (
    WRITE_CHANNEL_CONTROL,
    WRITE_CHANNEL_COOL_CONTROL,
    WRITE_CHANNEL_ECO,
    WRITE_CHANNEL_CHARGE_MODE,
    WRITE_CHANNEL_CHARGE_CURRENT,
    WRITE_CHANNEL_CHARGE_PHASES,
    WRITE_CHANNEL_BATTERY_MODE,
    WRITE_CHANNEL_BATTERY_SETPOINT,
    WRITE_CHANNEL_BATTERY_SETPOINT_PV_FOLLOW,
    WRITE_CHANNEL_BATTERY_SETPOINT_LOAD_FOLLOW,
    *(c + WRITE_CHANGES_SUFFIX for c in WRITE_BUDGET_CHANNELS),
    *(c + WRITE_PAUSED_SUFFIX for c in WRITE_BUDGET_LOCKING_CHANNELS),
)



_LOGGER = logging.getLogger(__name__)


def _merge_preset_value_map(
    device: dict[str, Any], value_map: dict | None
) -> dict[str, Any]:
    """#40: merge die value-Slots eines Vendor-Presets in einen Device-
    Record. Default-DENY: nur Keys aus `PRESET_VALUE_SLOTS` werden
    übernommen, verbatim als String. Die value_map-Keys SIND die
    Connector-CONF-Keys (die Backend-`api_name`-Übersetzung ist
    backend-seitig) → direkter Merge, kein Mapping nötig. Gibt denselben
    dict zurück, wenn sich nichts ändert (Caller skippt dann den Reload)."""
    changes = {
        key: str(val)
        for key, val in (value_map or {}).items()
        if key in PRESET_VALUE_SLOTS and str(val) != str(device.get(key, ""))
    }
    if not changes:
        return device
    return {**device, **changes}


class CommandDispatcherMixin:
    """Mixin carrying the SSE command-apply + hold-enforcement methods
    for :class:`CrowdergyCoordinator`."""

    async def _self_heal_holds(self, device_ids: list[str]) -> None:
        """Hold-loop self-heal. `_apply_device_state` only fires on
        is_on *transitions* coming through the SSE WS — but the MPC
        tick re-decides the same state every 5 minutes, and HA
        restarts wipe live hold tasks. Without this guard, a device
        that should be ON loses its periodic re-write the moment a
        transition is missed (warmwasser case 2026-05-22: hysteresis
        53→60, MPC writes "60" once, register reverts, next MPC tick
        is also "60" → no transition → no rewrite → device stays
        off). Walks each Crowdergize-active device once per tick and
        restarts the hold task if it's gone.

        Früher Skip ohne Remote-Control-Consent: das zentrale Gate in
        `_apply_device_state` würde ohnehin greifen, aber so läuft kein
        nutzloses Diffing und das Log bleibt eindeutig.

        Früher Skip bei SSE-Staleness (derselbe Threshold wie der Bail im
        `_hold_loop`): sonst würde der Self-Heal während eines
        Backend-Outages jeden 30-s-Tick den gecachten Zustand
        zurückschreiben und einen User-Eingriff überschreiben.
        """
        if not self._remote_control_allowed("hold-self-heal"):
            return
        staleness = time.time() - self.state.last_sse_event_at
        if staleness > SSE_STALE_THRESHOLD_S:
            _LOGGER.debug(
                "hold self-heal: skipping — Crowdergy SSE silent for "
                "%.1fs (> %ds), user keeps manual control",
                staleness, SSE_STALE_THRESHOLD_S,
            )
            return
        for device_id in device_ids:
            if not self.state.active_state.get(device_id, False):
                continue
            if device_id not in self.state.on_state:
                continue  # never commanded — don't synthesise a write
            task = self.state.hold_tasks.get(device_id)
            if task is not None and not task.done():
                continue
            dev = next(
                (d for d in self.devices if d.get(CONF_DEVICE_ID) == device_id),
                None,
            )
            if dev is None:
                continue
            # Hold-Mode: auto (Default) und always rewriten, never skipt.
            mode = (
                dev.get(CONF_ENTITY_CONTROL_HOLD)
                or ENTITY_CONTROL_HOLD_AUTO
            )
            if mode == ENTITY_CONTROL_HOLD_NEVER:
                continue  # user opted out of periodic rewriting
            await self._apply_device_state(
                device_id, self.state.on_state[device_id]
            )

    async def async_post_command(
        self, device_id: str, payload: dict[str, Any]
    ) -> bool:
        """POST a command body to the backend in the schema it expects.

        Payload must include `action` plus the action-specific fields the
        backend's DeviceCommand schema demands, e.g.:
          {"action": "toggle_active", "is_active": True}
        (P3 2026-06-11: das frühere `set_soc_min`-Beispiel entfernt —
        die Action existiert backend-seitig nicht mehr; einziger
        Connector-Caller ist der Crowdergize-Switch mit toggle_active.)
        """
        try:
            response = await self._authenticated_request(
                "POST",
                f"/api/v1/devices/{device_id}/commands",
                json=payload,
            )
            response.raise_for_status()
            return True
        except (httpx.HTTPStatusError, httpx.RequestError) as err:
            _LOGGER.error("Command failed: %s", err)
            return False

    # ── Inbound SSE: commands pushed from the Crowdergy backend ────────────
    # SSE-Stream-Reader extrahiert nach `sse_client.py` (FEAT-5 Phase B,
    # 2026-06-09). Coordinator hält nur noch SSEClient-Instanz +
    # Consumer-Task; das Stream-Reading + Reconnect-Backoff + Auth-
    # Refresh-Trigger leben drüben. Vorteile: testbar ohne Apply-Stack,
    # 512-Slot-Queue als Backpressure gegen hängende Apply-Calls.

    async def _handle_ws_message(self, data: dict[str, Any]) -> None:
        # Update liveness clock for the charge-mode hold-loop kill
        # switch — any received message (ping included) counts as
        # "Crowdergy still talking to us". The 15-s server ping is
        # the most common message type when nothing else is changing.
        self.state.last_sse_event_at = time.time()
        # Box-Consent-Gate (Phase 4): ohne Remote-Control-Consent werden
        # eingehende Steuer-Frames komplett ignoriert — keine Entity-
        # Writes, keine Hold-Loops, kein Cache-Sync. Liveness-Clock oben
        # bleibt aktuell (der Stream selbst ist kein Steuer-Akt).
        if not self._consent(OPT_CONSENT_REMOTE_CONTROL):
            return
        # #40: device_update — ein iOS-`apply-preset` hat ein Vendor-Preset
        # auf dieses Gerät gestempelt + gebroadcastet. Wir ziehen den VOLLEN
        # value_map aus dem Store und mergen ihn in die lokale Device-Config
        # (insb. die non-1:1-Batterie-Modi, die das Backend bewusst nicht
        # schreibt). Bewusst hinter dem Remote-Control-Consent-Gate — ohne
        # Steuer-Consent steuert der Connector ohnehin nicht.
        if data.get("type") == "device_update":
            await self._apply_preset_from_backend(data.get("device_id"))
            return
        # Telemetry mirror frames carry device-level state changes the user
        # may have driven from the iOS app. We watch two flags:
        #   - is_active (Crowdergize consent) — just update the local cache
        #     so the HA switch entity reflects the right value.
        #   - is_on (current on/off state) — drive the actual entity write
        #     using the user-configured entity_control + value_on/value_off.
        if data.get("type") == "telemetry":
            device_id = data.get("device_id")
            payload = data.get("data") or {}
            if not device_id:
                return
            # Echo of our own telemetry PATCH: the backend tags these
            # frames with a top-level `origin: "telemetry"`. They report
            # state we just measured, not a command — acting on a delayed
            # echo could revert a quick local switch in HA. No side
            # effects, no cache overwrite. Frames without the key (command
            # mirrors, older backends) take the regular path below.
            if data.get("origin") == "telemetry":
                _LOGGER.debug(
                    "Crowdergy SSE telemetry echo ignored: device=%s keys=%s",
                    device_id, sorted(payload),
                )
                return
            # v3.9.2: manuelle App-Befehle kommen als
            # telemetry-Frames mit `is_on`/`is_active`. Ohne dieses Log
            # war „kommt manueller Befehl durch?"-Diagnose blind —
            # einzige Signatur war ein späterer state-resync-Reapply.
            # 2026-06-09 (Cluster D): von WARNING → DEBUG runter — bei
            # 10+ Devices und 30s Heartbeat-Echos lief das auf ~1200
            # WARNINGs/Stunde und wuchs home-assistant.log unnötig.
            # Aktivierung via `logger:` config oder ENV `LOG_LEVEL=DEBUG`.
            if any(k in payload for k in ("is_active", "is_on", "cool_on", "room_setpoint_c")):
                _LOGGER.debug(
                    "Crowdergy SSE telemetry frame: device=%s is_active=%s is_on=%s "
                    "cool_on=%s room_setpoint=%s",
                    device_id,
                    payload.get("is_active"),
                    payload.get("is_on"),
                    payload.get("cool_on"),
                    payload.get("room_setpoint_c"),
                )
            if "is_active" in payload:
                await self._apply_active_transition(
                    device_id, bool(payload["is_active"])
                )
            # v3.6.4: cool_on VOR is_on verarbeiten — `_cool_state`
            # muss gesetzt sein bevor `_apply_device_state(False)` läuft,
            # sonst sieht der Skip-Guard auf der heat-side `_cool_state`
            # als False und schreibt "off" auf die climate-Entity die
            # gerade vom cool-Pfad mit "cool" gefüllt wurde.
            if "cool_on" in payload:
                new_cool = bool(payload["cool_on"])
                if self.state.cool_state.get(device_id) != new_cool:
                    self.state.cool_state[device_id] = new_cool
                    self._sync_field_into_data(device_id, "cool_on", new_cool)
                    await self._apply_cool_state(device_id, new_cool)
            # (#341) Raum-Sollwert der modulierenden Heizung: kommt in jedem
            # heizenden Solver-Tick und ersetzt value_on auf der Steuer-
            # Entity (+ ECO-Spiegel). Einen Vorlauf schreibt der Connector
            # nie — den regelt die WP nach ihrer Heizkurve.
            setpoint_val: float | None = None
            setpoint_via_device_state = False
            if "room_setpoint_c" in payload:
                try:
                    setpoint_val = float(payload["room_setpoint_c"])
                except (ValueError, TypeError):
                    setpoint_val = None
            if "is_on" in payload:
                new_on = bool(payload["is_on"])
                if self.state.on_state.get(device_id) != new_on:
                    self.state.on_state[device_id] = new_on
                    self._sync_field_into_data(device_id, "is_on", new_on)
                    # Ein Sollwert gilt nur für den Heizlauf, in dem er
                    # kam. Kommt der neue gleich mit, schreibt
                    # `_apply_device_state` ihn statt value_on — ein Write.
                    self.state.room_setpoint_control.pop(device_id, None)
                    if setpoint_val is not None and new_on:
                        self._note_room_setpoint(device_id, setpoint_val)
                        setpoint_via_device_state = True
                    await self._apply_device_state(device_id, new_on)
            if setpoint_val is not None and not setpoint_via_device_state:
                await self._apply_room_setpoint(device_id, setpoint_val)
            return

        # `command` frames are mostly handled via the telemetry mirror
        # above. The one that still needs explicit handling is
        # `set_charge_mode` (wallbox Lademodus), which writes a
        # dedicated entity_charge_mode select entity outside the
        # generic entity_control mechanism.
        if data.get("type") == "command":
            action = data.get("action")
            device_id = data.get("device_id")
            value = data.get("value")
            # Frame-Logging: alle action-relevanten Keys (außer
            # Boilerplate). Vorgängerversion printete nur `value`, was
            # für Battery-Frames immer None ist (Battery liest `mode` +
            # `setpoint_kw` aus separaten Keys) — das war misleading bei
            # „kommt Steuerung durch"-Diagnose. v3.9.2.
            payload_keys = {
                k: v for k, v in data.items()
                if k not in ("type",)
            }
            # P3: WARNING → DEBUG. Command-Frames sind
            # Normalbetrieb (jeder Solver-Tick); als WARNING wuchs
            # home-assistant.log unnötig — analog zum Telemetry-Frame-
            # Log (Cluster D 2026-06-09).
            _LOGGER.debug("Crowdergy SSE command frame: %s", payload_keys)
            # (#350) AI aus ⇒ Crowdergy steuert nicht. Nur ein Hand-Befehl
            # des Users (`origin: "user"`: App-Befehl, Not-Aus) wird
            # ausgeführt — jedes autonome Kommando verworfen, egal welcher
            # Backend-Pfad es schickt (Feld 2026-10-04: ein zweiter
            # Connector-Eintrag mit AI aus überschrieb die Ladung der Box).
            if (
                action in ("set_charge_mode", "pv_follow")
                and device_id
                and self._ai_off(device_id)
                and data.get("origin") != "user"
            ):
                _LOGGER.info(
                    "%s für %s verworfen — Crowdergy AI ist für das Gerät "
                    "aus (nur Hand-Befehle werden ausgeführt)",
                    action, device_id,
                )
                return
            # #292: lokaler PV-Überschuss-Regler (pv_follow.py).
            if action == "pv_follow" and device_id:
                await self._start_pv_follow(device_id, data)
                return
            if action == "pv_follow_stop" and device_id:
                await self._stop_pv_follow(
                    device_id, write_stop=True, reason="Schalter aus",
                )
                return
            if action == "set_charge_mode" and device_id:
                # Dispatch nach Device-Typ:
                #   * battery  → Phase 3 Option D: Lademodus-Select +
                #                Power-Setpoint-Number
                #   * wallbox  → Lademodus-Select (Mode-String-Dispatch)
                dev = next(
                    (d for d in self.devices
                     if d.get(CONF_DEVICE_ID) == device_id),
                    None,
                )
                # P3: unbekannte device_id fiel vorher in
                # den Wallbox-Else-Zweig (Cancel-Hold / Apply für ein
                # Gerät das es lokal nicht gibt). Frame ignorieren.
                if dev is None:
                    _LOGGER.debug(
                        "set_charge_mode: unknown device_id %s — "
                        "ignoring command frame", device_id,
                    )
                    return
                dev_type = dev.get(CONF_DEVICE_TYPE, "")
                if dev_type == "battery":
                    # backend#401: mit `pv_follow` regelt der Connector den
                    # Lade-Setpoint lokal nach (battery_pv_follow.py).
                    await self._handle_battery_command(device_id, data)
                else:
                    # #292: ein normaler Dispatch beendet den lokalen
                    # PV-Regler — das Kommando unten schreibt den Zustand.
                    await self._stop_pv_follow(
                        device_id, write_stop=False, reason="Solver-Dispatch",
                    )
                    # Wallbox: Lademodus-String + optionaler Ladestrom.
                    # `current_a` (ganze Ampere) kommt vom Backend NUR im
                    # Power-Modus auf Boxen mit gemappter Ladestrom-Entity
                    # Connector schreibt ihn VOR dem Modus.
                    if value is None:
                        self._cancel_charge_mode_hold(device_id)
                    else:
                        current_a = data.get("current_a")
                        # 1/3-Phasen-Umschaltung: explizite
                        # Phasenzahl vom Solver, nur im Power-Modus auf
                        # Boxen mit gemappter Phasen-Entity.
                        phases = data.get("phases")
                        await self._apply_charge_mode(
                            device_id, str(value),
                            charge_current_a=(
                                int(current_a)
                                if current_a is not None
                                else None
                            ),
                            charge_phases=(
                                int(phases)
                                if phases is not None
                                else None
                            ),
                        )

    async def _apply_preset_from_backend(self, device_id: str | None) -> None:
        """#40 (Folge von Backend #38): auf ein `device_update` das vom
        iOS-Picker gestempelte Vendor-Preset aus dem Store ziehen und den
        VOLLEN value_map in die lokale Device-Config mergen. Das Backend
        schreibt nur die 1:1-Spalten (charge_mode_value_*); die
        non-1:1-Batterie-Modi (`value_battery_mode_active/passive`) löst der
        Connector hier auf. NIE stumm — der iOS-Apply IST die
        User-Bestätigung. Failures werden geloggt, crashen nie die
        Dispatch-Loop.
        """
        if not device_id:
            return
        dev = next(
            (d for d in self.devices if d.get(CONF_DEVICE_ID) == device_id),
            None,
        )
        if dev is None:
            _LOGGER.debug(
                "device_update: unbekannte device_id %s — ignoriert", device_id
            )
            return
        try:
            resp = await self._authenticated_request(
                "GET", f"/api/v1/devices/{device_id}"
            )
            if resp.status_code >= 400:
                _LOGGER.warning(
                    "device_update: GET device %s → %s", device_id, resp.status_code
                )
                return
            body = resp.json()
            vendor = body.get("vendor")
            model = body.get("model")
            if not vendor or not model:
                # Kein Profil gesetzt (oder zurückgesetzt) — nichts anzuwenden.
                return
            dev_type = dev.get(CONF_DEVICE_TYPE) or body.get("type")
            lookup = await self._authenticated_request(
                "GET", "/api/v1/crowd-presets/lookup",
                params={"device_type": dev_type, "vendor": vendor},
            )
            if lookup.status_code >= 400:
                _LOGGER.warning(
                    "device_update: preset-lookup (%s/%s) → %s",
                    dev_type, vendor, lookup.status_code,
                )
                return
            presets = (lookup.json() or {}).get("presets", [])
            preset = next((p for p in presets if p.get("model") == model), None)
            if preset is None:
                _LOGGER.warning(
                    "device_update: Preset %s/%s/%s nicht im Lookup",
                    dev_type, vendor, model,
                )
                return
            merged = _merge_preset_value_map(dev, preset.get("value_map"))
            if merged is dev:
                _LOGGER.debug(
                    "device_update: value_map für %s unverändert — kein Reload",
                    device_id,
                )
                return
            new_devices = [
                merged if d.get(CONF_DEVICE_ID) == device_id else d
                for d in self.entry.data.get(CONF_DEVICES, [])
            ]
            self.hass.config_entries.async_update_entry(
                self.entry,
                data={**self.entry.data, CONF_DEVICES: new_devices},
            )
            _LOGGER.info(
                "device_update: Preset %s/%s auf Gerät %s angewendet — Reload",
                vendor, model, device_id,
            )
            # Reload ENTKOPPELT planen: ein direktes `async_reload` würde die
            # SSE-Consumer-Task (in der dieser Handler läuft) mitten im Lauf
            # canceln. `async_create_task` läuft erst nach der Rückkehr.
            self.hass.async_create_task(
                self.hass.config_entries.async_reload(self.entry.entry_id)
            )
        except Exception:  # Dispatch-Loop nie crashen lassen
            _LOGGER.exception(
                "device_update: Preset-Apply für %s fehlgeschlagen", device_id
            )

    async def _apply_charge_mode(
        self,
        device_id: str,
        mode: str,
        *,
        schedule_hold: bool = True,
        charge_current_a: int | None = None,
        charge_phases: int | None = None,
        skip_unchanged: bool = False,
    ) -> bool:
        """Write the device's configured entity_charge_mode entity.

        `skip_unchanged=True` (current change of the local PV controller):
        phase and mode are not written again when their entity already
        shows the requested option — only the current changes there. A
        select that shows anything else is written as before.

        Two domains supported:
          * `select` / `input_select` — `select.select_option` with the
            mode string as the option. Used by wallbox Lademodus and by
            batteries whose mode-entity happens to be a select.
          * `number` / `input_number` — `number.set_value` with the
            mode string parsed as a float. Used by batteries whose
            mode-entity is a number taking e.g. +5000 / 0 / -5000 W.

        `charge_current_a` (2026-06-20, wallbox only): when the backend
        sent an AI-chosen charging current (whole Amps, Power mode on a
        box with a mapped `entity_wallbox_charge_current_a`), it's
        written to that number entity BEFORE the mode select — so the
        box already has the right current when it flips to Power. None
        leaves the current entity untouched (Solar/Lock, or a binary
        full-power box). The held value is cached so the hold-loop
        re-writes the current alongside the mode.

        `schedule_hold=True` (the default for fresh SSE commands)
        replaces any existing hold-loop task for this device with one
        that re-writes the same value every `CHARGE_MODE_HOLD_INTERVAL`
        seconds. The loop is what keeps inverters that reset their
        mode after ~15 s of silence (Kostal, BYD, some Sungrow firmware)
        actually obeying Crowdergy's commanded mode. The hold loop
        itself calls this method with `schedule_hold=False` so it
        doesn't keep reseeding its own task.

        CN-1: zentrales Consent-Gate — alle Caller (SSE-Dispatch,
        Snapshot/Restore, Charge-Mode-Hold-Loop) sind cloud-getrieben,
        siehe `_remote_control_allowed`. Gate deckt damit auch den
        Hold-Start (`_start_charge_mode_hold`) ab, der nur von hier
        aus erreichbar ist.

        Returns True only when every attempted write (phase, current,
        mode) went through — the local PV controller (#292) commits its
        state on that. Gate/breaker/mapping refusals and failed service
        calls return False; the other callers ignore the result.
        """
        if not self._remote_control_allowed("_apply_charge_mode"):
            return False
        # (#350) AI aus: ein Hand-Befehl wird EINMAL geschrieben, nie
        # gehalten — ein Hold schriebe den Modus alle 15 s zurück und
        # überstimmte damit jeden anderen, der die Box bedient. Ein evtl.
        # noch laufender Hold endet hier.
        log_level = logging.WARNING if schedule_hold else logging.DEBUG
        if schedule_hold and self._ai_off(device_id):
            self._cancel_charge_mode_hold(device_id)
            schedule_hold = False
        dev = next(
            (d for d in self.devices if d.get(CONF_DEVICE_ID) == device_id),
            None,
        )
        if dev is None:
            _LOGGER.warning(
                "set_charge_mode: no matching device config for %s",
                device_id,
            )
            return False
        entity_id = dev.get(CONF_ENTITY_CHARGE_MODE, "") or ""
        if not entity_id:
            _LOGGER.warning(
                "set_charge_mode: device %s has no entity_charge_mode "
                "configured", device_id,
            )
            return False
        domain = entity_id.split(".", 1)[0]
        # Tagesbudget der Moduswechsel (nur Wallbox): der Wechsel über
        # dem Budget wird durch einen Write in den sicheren Modus
        # ersetzt; danach bis Mitternacht nur noch dieser Modus.
        # Mit AI aus kommt hier nur ein Hand-Befehl an — der geht immer.
        if dev.get(CONF_DEVICE_TYPE) == "wallbox" and not self._ai_off(device_id):
            safe_mode = self._wallbox_safe_mode(dev)
            gate = self._budget_gate(
                device_id, WRITE_CHANNEL_CHARGE_MODE, mode, safe_mode,
            )
            if gate != "write":
                if gate == "trip":
                    self._cancel_charge_mode_hold(device_id)
                    if safe_mode is not None:
                        await self._apply_charge_mode(
                            device_id, safe_mode, schedule_hold=False,
                        )
                return False
        # (#136) Schreib-Circuit-Breaker — EIN Zähl-Tick je Apply
        # (Phase/Strom/Modus zählen als ein Kommando; sie feuern nur
        # gemeinsam). Getrippt → gar nichts schreiben.
        if not self._write_allowed(device_id, entity_id):
            return False
        ok = True
        # First write (fresh SSE command) keeps the WARNING so the
        # user sees Crowdergy acting; the hold-loop rewrites drop to
        # DEBUG so a healthy 15-s cadence doesn't flood the HA log
        # (`log_level` is set above, before the AI-off downgrade).
        _LOGGER.log(log_level, "set_charge_mode: %s → %s", entity_id, mode)
        # Update the held value BEFORE the actual write so any in-
        # flight old hold-tick that wakes up between our cancel and
        # its next read still sees the new value rather than re-
        # writing the previous one. Race-safe even if `_start_charge_
        # mode_hold` below loses the cancel race.
        if schedule_hold:
            self.state.held_charge_mode[device_id] = mode
            if charge_current_a is not None:
                self.state.held_charge_current[device_id] = int(charge_current_a)
            else:
                self.state.held_charge_current.pop(device_id, None)
            if charge_phases is not None:
                self.state.held_charge_phases[device_id] = int(charge_phases)
            else:
                self.state.held_charge_phases.pop(device_id, None)

        # 1/3-Phasenzahl VOR dem Strom schreiben: die
        # Ampere-Zahl bedeutet je Phasenzahl das Dreifache an Leistung —
        # erst der Grobregler (Phase), dann der Feinregler (Strom), dann
        # der Modus. „Auto" wird nie geschrieben; ohne gemappte Entity/
        # Werte wird das Feld still ignoriert (fail-soft — das Backend
        # sendet `phases` nur bei gemeldeter Capability). Eigenes
        # try/except — ein Phasen-Write-Fehler blockiert nie Strom/Modus.
        if charge_phases is not None:
            phase_entity = (
                dev.get(CONF_ENTITY_WALLBOX_PHASE_MODE, "") or ""
            )
            phase_value = (
                dev.get(CONF_VALUE_WALLBOX_PHASE_1, "")
                if int(charge_phases) == 1
                else dev.get(CONF_VALUE_WALLBOX_PHASE_3, "")
            ) or ""
            if (
                skip_unchanged and phase_entity and phase_value
                and self._read_string(phase_entity) == phase_value
            ):
                _LOGGER.debug(
                    "set_charge_mode: %s already %s — not written again",
                    phase_entity, phase_value,
                )
            elif phase_entity and phase_value:
                phase_domain = phase_entity.split(".", 1)[0]
                _LOGGER.log(
                    log_level,
                    "set_charge_mode: %s → %s (%d-phasig)",
                    phase_entity, phase_value, int(charge_phases),
                )
                try:
                    self._count_write(device_id, WRITE_CHANNEL_CHARGE_PHASES)
                    await self.hass.services.async_call(
                        phase_domain, "select_option",
                        {"entity_id": phase_entity, "option": phase_value},
                        blocking=True,
                    )
                except Exception as err:
                    _LOGGER.exception(
                        "set_charge_mode: phase write FAILED for %s: %s",
                        phase_entity, err,
                    )
                    ok = False
            else:
                _LOGGER.debug(
                    "set_charge_mode: phases=%s ignoriert — Phasen-Entity/"
                    "-Werte nicht gemappt für %s", charge_phases, device_id,
                )

        # Wallbox-Ladestrom (Ampere) ZUERST schreiben, damit die Box den
        # Strom schon hat wenn der Power-Modus gleich darunter greift
        # (analog Battery-Setpoint vor Lademodus). Eigenes try/except —
        # ein fehlender Strom-Write darf den Modus-Write nie blockieren.
        if charge_current_a is not None:
            current_entity = (
                dev.get(CONF_ENTITY_WALLBOX_CHARGE_CURRENT, "") or ""
            )
            if current_entity:
                cur_domain = current_entity.split(".", 1)[0]
                _LOGGER.log(
                    log_level,
                    "set_charge_mode: %s → %d A",
                    current_entity, int(charge_current_a),
                )
                try:
                    # (#135) Ampere gegen die Grenzen der Number-Entity
                    # klemmen (Box-Rating).
                    current_value = int(self._clamp_write_value(
                        current_entity, cur_domain, float(charge_current_a),
                    ))
                    self._count_write(device_id, WRITE_CHANNEL_CHARGE_CURRENT)
                    await self.hass.services.async_call(
                        cur_domain, "set_value",
                        {"entity_id": current_entity, "value": current_value},
                        blocking=True,
                    )
                except Exception as err:
                    _LOGGER.exception(
                        "set_charge_mode: charge-current write FAILED "
                        "for %s: %s", current_entity, err,
                    )
                    ok = False
        try:
            if (
                skip_unchanged and ok
                and domain in ("select", "input_select")
                and self._read_string(entity_id) == mode
            ):
                # The box already sits in this mode; `last_written_value`
                # keeps the value of the write that put it there.
                _LOGGER.debug(
                    "set_charge_mode: %s already %s — not written again",
                    entity_id, mode,
                )
            elif domain in ("select", "input_select"):
                # (#152) Auch der Lademodus ist ein kommandierter Zustand —
                # gleiche Bezugsgroesse wie beim entity_control, damit die
                # Wirkungs-Kontrolle fuer ALLE Geraetetypen dieselbe ist.
                self.state.last_written_value[device_id] = str(mode)
                self._note_change(device_id, WRITE_CHANNEL_CHARGE_MODE, mode)
                self._count_write(device_id, WRITE_CHANNEL_CHARGE_MODE)
                await self.hass.services.async_call(
                    domain, "select_option",
                    {"entity_id": entity_id, "option": mode},
                    blocking=True,
                )
            elif domain in ("number", "input_number"):
                try:
                    value = float(mode)
                except (TypeError, ValueError):
                    _LOGGER.warning(
                        "set_charge_mode: '%s' is not numeric, can't write "
                        "to %s entity %s", mode, domain, entity_id,
                    )
                    return False
                # (#135) Numeric modes are clamped against the entity's
                # limits like every other numeric write. A clamp means the
                # configured mode value can never be reached — flagged as
                # `control_value_rejected` via `device_id` (battery/wallbox
                # have no entity_control, so the charge-mode entity is the
                # primary control entity here). The hold re-writes this
                # same clamped value, and the effect check compares
                # against it (`last_written_value`).
                value = self._clamp_write_value(
                    entity_id, domain, value, device_id=device_id,
                )
                self.state.last_written_value[device_id] = str(value)
                self._note_change(device_id, WRITE_CHANNEL_CHARGE_MODE, mode)
                self._count_write(device_id, WRITE_CHANNEL_CHARGE_MODE)
                await self.hass.services.async_call(
                    domain, "set_value",
                    {"entity_id": entity_id, "value": value},
                    blocking=True,
                )
            else:
                _LOGGER.warning(
                    "set_charge_mode: entity %s domain %s not supported "
                    "(expected select / number)", entity_id, domain,
                )
                ok = False
        except Exception as err:
            # Ein nicht antwortendes Ziel-Gerät scheitert bei jedem
            # Hold-Tick erneut: nur der erste Fehlschlag einer Serie
            # trägt den Traceback, Folgefehler sind ein Einzeiler.
            streak = self.state.charge_mode_fail_streak.get(device_id, 0) + 1
            self.state.charge_mode_fail_streak[device_id] = streak
            if streak == 1:
                _LOGGER.exception(
                    "set_charge_mode service call failed: %s", err
                )
            else:
                _LOGGER.warning(
                    "set_charge_mode service call still failing for %s "
                    "(%d in a row): %s", entity_id, streak, err,
                )
            ok = False
        else:
            if domain in ("select", "input_select", "number", "input_number"):
                streak = self.state.charge_mode_fail_streak.pop(device_id, 0)
                if streak:
                    _LOGGER.warning(
                        "set_charge_mode: %s reachable again after %d "
                        "failed writes", entity_id, streak,
                    )

        if schedule_hold:
            self._start_charge_mode_hold(device_id)
        return ok

    def _start_charge_mode_hold(self, device_id: str) -> None:
        """Replace any existing charge_mode hold task for this device.
        Idempotent — cancelling a not-yet-started task is a no-op.

        Respektiert ENTITY_CONTROL_HOLD: auto/always → hold-loop läuft,
        never → User-Opt-Out, kein Re-Write nach dem ersten Apply.
        """
        prev = self.state.charge_mode_hold_tasks.pop(device_id, None)
        if prev is not None and not prev.done():
            prev.cancel()
        # #B2: ein frisches Kommando bedeutet lebende Cloud — ein noch
        # wartender Lease-Expiry-Task ist damit obsolet.
        self._cancel_charge_mode_lease_expiry(device_id)
        dev = next(
            (d for d in self.devices if d.get(CONF_DEVICE_ID) == device_id),
            None,
        )
        if dev is None:
            return
        mode = dev.get(CONF_ENTITY_CONTROL_HOLD) or ENTITY_CONTROL_HOLD_AUTO
        if mode == ENTITY_CONTROL_HOLD_NEVER:
            return
        # 2026-06-09 (Cluster B Connector Review #11): von
        # async_create_task auf async_create_background_task — Symmetrie
        # mit _hold_tasks und damit HA's Shutdown-Tracker beide
        # Hold-Loop-Familien gleich behandelt.
        self.state.charge_mode_hold_tasks[device_id] = self.hass.async_create_background_task(
            self._charge_mode_hold_loop(device_id),
            name=f"theothergas_charge_mode_hold_{device_id}",
        )

    async def _apply_active_transition(
        self, device_id: str, new_value: bool
    ) -> None:
        """Adopt an `is_active` (Crowdergy AI) change and run its side
        effects exactly once per transition. Shared by the SSE telemetry
        mirror and the HA switch (`switch.py`): the switch used to set the
        cache optimistically, so the backend's echo frame saw no change and
        the AI-off handover (safe default, hold/PV-controller teardown)
        never ran when AI was switched off from Home Assistant.

        The pre-AI charge mode is deliberately NOT restored on AI off —
        the wallbox handover only tears down holds, afterwards the box
        belongs to the user.
        """
        if self.state.active_state.get(device_id) == new_value:
            return
        self.state.active_state[device_id] = new_value
        self._sync_field_into_data(device_id, "is_active", new_value)
        if new_value:
            # AI on → force an entity_control write + start the hold loop
            # from the cached desired state. Without this nothing happens
            # until the backend publishes the FIRST is_on *transition*,
            # which never comes when the device already matches the
            # solver's decision (backend publishes on change only).
            desired_on = bool(self.state.on_state.get(device_id, False))
            await self._apply_device_state(device_id, desired_on)
        else:
            await self._handover_ai_off(device_id)

    async def _handover_ai_off(self, device_id: str) -> None:
        """AI-Off-Übergabe (Crowdergize an → aus): sicheren Default
        schreiben und alle Holds abräumen, danach gehört das Gerät dem
        User. Gerufen vom `is_active=False`-Frame UND vom State-Resync,
        wenn der Frame verloren ging (Not-Aus bei getrennter SSE) —
        sonst schriebe der Charge-Mode-Hold den letzten AI-Befehl weiter."""
        # Crowdergize off → schreibe einen sicheren
        # Default-State, statt den letzten AI-Zustand
        # hängen zu lassen. User-Erwartung 2026-05-30:
        # SG-Ready bleibt nicht auf „Erhöht", Batterie
        # nicht auf force-charge. Wallbox-Spezialpfad
        # (snapshot/restore) lief schon oben.
        dev = next(
            (d for d in self.devices
             if d.get(CONF_DEVICE_ID) == device_id),
            None,
        )
        dev_type = (dev or {}).get(CONF_DEVICE_TYPE, "")
        if dev_type == "battery":
            # v3.8.0 AI-off Battery-Übergabe:
            # Lademodus auf "Passiv" schreiben → HA-
            # Automation lässt den Setpoint los, WR
            # übernimmt PV-Native-Priority.
            self._cancel_charge_mode_hold(device_id)
            self._stop_battery_pv_follow(device_id, reason="AI aus")
            self._stop_battery_load_follow(device_id, reason="AI aus")
            await self._apply_battery_setpoint(
                device_id, "passive", 0.0,
            )
        elif dev_type == "wallbox":
            # #292: lokaler PV-Regler endet mit der AI; lädt die Box
            # gerade, bleibt sie im Stopp-Zustand (solar/lock) zurück.
            await self._stop_pv_follow(
                device_id, write_stop=True, reason="AI aus",
            )
            # AI-OFF-Cleanup für die Wallbox: nur den
            # Charge-Mode-Hold-Loop abräumen, damit der
            # User die Wallbox manuell übernehmen kann.
            # Der Solver-Lademodus wird NICHT auf einen
            # früheren Wert zurückgesetzt (E-2 / XR-1,
            # 2026-06-11: der Restore-Pfad ist tot —
            # Backend sendet `charge_mode_value_crowdergy`
            # nicht mehr).
            self._cancel_charge_mode_hold(device_id)
        elif dev_type in ("heating", "warmwater", "aircon", "generic"):
            # entity_control auf value_off — sorgt
            # dafür dass das Gerät definitiv stoppt.
            # _apply_device_state startet danach den
            # hold-loop; den wollen wir hier NICHT
            # → direkt nach dem write die hold-loop
            # canceln (siehe unten).
            await self._apply_device_state(device_id, False)
            # Cooling-side auf off bringen falls cool_on
            # war (SG-Ready / climate / dedizierter
            # Kühl-Switch — alle drei Pfade über
            # _apply_cool_state).
            try:
                await self._apply_cool_state(device_id, False)
            except Exception:
                # Cool-state ist optional; nicht
                # blockieren wenn Helper bei diesem
                # device nichts schreiben kann.
                pass
        # Cancel hold-loop NACH dem explicit write,
        # sodass der letzte write das Letzte ist was
        # wir auf das entity_control schreiben — danach
        # ist das Gerät dem User überlassen.
        self._cancel_hold(device_id)
        self.state.room_setpoint_control.pop(device_id, None)

    def _ai_off(self, device_id: str) -> bool:
        """(#350) Crowdergy AI für dieses Gerät ausdrücklich aus? Ein noch
        unbekannter Zustand (vor dem Bootstrap) zählt NICHT als aus — das
        Backend schickt autonome Kommandos ohnehin nur an Geräte mit AI an."""
        return self.state.active_state.get(device_id) is False

    def _cancel_charge_mode_hold(self, device_id: str) -> None:
        """Stop the per-device charge_mode hold and drop the cached
        held value. Called on `passive` commands (worker signals
        inverter should follow its own logic) and on device removal.
        """
        self.state.held_charge_mode.pop(device_id, None)
        self.state.held_charge_current.pop(device_id, None)
        self.state.held_charge_phases.pop(device_id, None)
        self.state.charge_mode_fail_streak.pop(device_id, None)
        task = self.state.charge_mode_hold_tasks.pop(device_id, None)
        if task is not None and not task.done():
            task.cancel()
        self._cancel_charge_mode_lease_expiry(device_id)

    # ── #B2: Kommandos als Lease — TTL-Expiry ────────────

    def _start_charge_mode_lease_expiry(self, device_id: str) -> None:
        """One-shot-Task nach dem SSE-Stale-Bail: wartet bis
        COMMAND_LEASE_TTL_S ohne SSE-Event verstrichen sind und schreibt
        dann EINMAL den per-Typ-Safe-Default. Ersetzt einen laufenden
        Lease-Task (idempotent)."""
        prev = self.state.charge_mode_lease_tasks.pop(device_id, None)
        if prev is not None and not prev.done():
            prev.cancel()
        self.state.charge_mode_lease_tasks[device_id] = (
            self.hass.async_create_background_task(
                self._charge_mode_lease_expiry(device_id),
                name=f"theothergas_charge_mode_lease_{device_id}",
            )
        )

    def _cancel_charge_mode_lease_expiry(self, device_id: str) -> None:
        task = self.state.charge_mode_lease_tasks.pop(device_id, None)
        if task is not None and not task.done():
            task.cancel()

    async def _charge_mode_lease_expiry(self, device_id: str) -> None:
        """Lease-Expiry (#B2): nach dem SSE-Stale-Bail des Hold-Loops
        bleibt auf einer Box mit stickigem Mode-Select (go-e) der
        zuletzt geschriebene Modus stehen — ein latchendes power/lock
        für die gesamte Cloud-Outage (Restlücke der Worker-Stall-
        Incidents 2026-07-19/20: „ganzer Prozess tot ⇒ nur ein
        Connector-seitiges Command-TTL hilft"). Dieser One-shot wartet,
        bis seit dem letzten SSE-Event COMMAND_LEASE_TTL_S verstrichen
        sind, und schreibt dann EINMAL den Safe-Default:

          * wallbox  → Solar-Modus, NUR wenn gemappt (NIE lock/power
            auf toter Cloud schreiben — ohne Solar-Modus bleibt die Box
            dem User überlassen).
          * battery  → passive (WR folgt nativ PV/Hauslast; nie eine
            unbeaufsichtigte Netz-Ladung stehen lassen).

        Kommt SSE vorher zurück → Abbruch ohne Write (der nächste
        MPC-Tick re-etabliert den Zustand ohnehin). Consent-Gate läuft
        in den `_apply_*`-Methoden (CN-1)."""
        try:
            while True:
                staleness = time.time() - self.state.last_sse_event_at
                if staleness <= SSE_STALE_THRESHOLD_S:
                    _LOGGER.debug(
                        "charge_mode lease: SSE recovered for %s — "
                        "expiry aborted", device_id,
                    )
                    return
                if staleness >= COMMAND_LEASE_TTL_S:
                    break
                await asyncio.sleep(
                    min(30.0, COMMAND_LEASE_TTL_S - staleness)
                )

            # (#350) AI aus ⇒ kein Safe-Default: das Gerät gehört dem User.
            if self._ai_off(device_id):
                return
            dev = next(
                (d for d in self.devices
                 if d.get(CONF_DEVICE_ID) == device_id),
                None,
            )
            if dev is None:
                return
            dev_type = dev.get(CONF_DEVICE_TYPE, "")
            if dev_type == "battery":
                _LOGGER.warning(
                    "charge_mode lease expired for %s — Crowdergy silent "
                    "for %ds, battery falls back to passive.",
                    device_id, COMMAND_LEASE_TTL_S,
                )
                self._stop_battery_pv_follow(device_id, reason="Lease abgelaufen")
                self._stop_battery_load_follow(
                    device_id, reason="Lease abgelaufen",
                )
                await self._apply_battery_setpoint(device_id, "passive", 0.0)
            elif dev_type == "wallbox":
                solar_value = (
                    dev.get(CONF_CHARGE_MODE_VALUE_SOLAR, "") or ""
                )
                if not solar_value:
                    _LOGGER.warning(
                        "charge_mode lease expired for %s — no solar "
                        "mode mapped, leaving the box to the user "
                        "(never writing lock/power on a dead cloud).",
                        device_id,
                    )
                    return
                _LOGGER.warning(
                    "charge_mode lease expired for %s — Crowdergy silent "
                    "for %ds, wallbox falls back to solar mode.",
                    device_id, COMMAND_LEASE_TTL_S,
                )
                await self._apply_charge_mode(
                    device_id, solar_value, schedule_hold=False,
                )
        except asyncio.CancelledError:
            raise
        except Exception:  # Dispatch-Loop nie crashen lassen
            _LOGGER.exception(
                "charge_mode lease expiry for %s crashed", device_id
            )
        finally:
            self.state.charge_mode_lease_tasks.pop(device_id, None)

    def _charge_mode_already_set(
        self,
        device_id: str,
        mode: str,
        charge_current_a: int | None,
        charge_phases: int | None,
    ) -> bool:
        """AUTO hold only: True when mode, current and phase entities all
        show the held values, so the hold tick has nothing to write.

        False — i.e. write as before — for `always`, for an unknown
        device, for an unreadable entity, and for HA helpers
        (`input_select` / `input_number`): a helper always shows what was
        last written into it, which says nothing about the device behind
        it (inverters that reset their mode when not refreshed are driven
        through such helpers)."""
        dev = next(
            (d for d in self.devices if d.get(CONF_DEVICE_ID) == device_id),
            None,
        )
        if dev is None:
            return False
        hold = dev.get(CONF_ENTITY_CONTROL_HOLD) or ENTITY_CONTROL_HOLD_AUTO
        if hold != ENTITY_CONTROL_HOLD_AUTO:
            return False
        checks: list[tuple[str, Any]] = [
            (dev.get(CONF_ENTITY_CHARGE_MODE, "") or "", mode),
        ]
        if charge_current_a is not None:
            current_entity = dev.get(CONF_ENTITY_WALLBOX_CHARGE_CURRENT, "") or ""
            if current_entity:
                checks.append((current_entity, int(self._clamp_write_value(
                    current_entity, current_entity.split(".", 1)[0],
                    float(charge_current_a), warn=False,
                ))))
        if charge_phases is not None:
            phase_entity = dev.get(CONF_ENTITY_WALLBOX_PHASE_MODE, "") or ""
            phase_value = (
                dev.get(CONF_VALUE_WALLBOX_PHASE_1, "")
                if int(charge_phases) == 1
                else dev.get(CONF_VALUE_WALLBOX_PHASE_3, "")
            ) or ""
            if phase_entity and phase_value:
                checks.append((phase_entity, phase_value))
        for entity_id, expected in checks:
            domain = entity_id.split(".", 1)[0]
            if domain not in ("select", "number"):
                return False
            if not self._states_match(
                self._read_string(entity_id), expected, domain,
            ):
                return False
        return True

    async def _charge_mode_hold_loop(self, device_id: str) -> None:
        """Re-write the last commanded charge_mode every
        CHARGE_MODE_HOLD_INTERVAL seconds. Bails when the held value
        is cleared (cancel via `_cancel_charge_mode_hold` — called on
        `passive` from the worker, on wallbox AI-off, on device
        removal, and on coordinator shutdown) OR when the SSE channel
        has been silent past
        SSE_STALE_THRESHOLD_S (Crowdergy backend / network unreachable
        → the inverter's native logic regains control rather than
        being stuck on the last command forever).

        (#350) Bails when the device's AI is off: Crowdergy never
        re-writes anything for an AI-off device — a manual tap is
        written once (`_apply_charge_mode`), never held. The hold used
        to keep running for manual taps, which made a connector entry
        with AI off overwrite the box every 15 s.
        """
        try:
            await asyncio.sleep(CHARGE_MODE_HOLD_INITIAL_DELAY)
            while True:
                mode = self.state.held_charge_mode.get(device_id)
                if mode is None:
                    return
                if self._ai_off(device_id):
                    self.state.held_charge_mode.pop(device_id, None)
                    self.state.held_charge_current.pop(device_id, None)
                    self.state.held_charge_phases.pop(device_id, None)
                    return
                # Liveness check: if Crowdergy isn't talking to us,
                # stop holding so the user's inverter can take over.
                # When SSE reconnects, the next MPC tick re-establishes
                # the hold via a fresh `set_charge_mode` event.
                staleness = time.time() - self.state.last_sse_event_at
                if staleness > SSE_STALE_THRESHOLD_S:
                    _LOGGER.warning(
                        "charge_mode hold: bailing for %s — Crowdergy "
                        "SSE silent for %.1fs (> %ds). Inverter "
                        "native logic resumes.",
                        device_id, staleness, SSE_STALE_THRESHOLD_S,
                    )
                    self.state.held_charge_mode.pop(device_id, None)
                    self.state.held_charge_current.pop(device_id, None)
                    self.state.held_charge_phases.pop(device_id, None)
                    # #B2: der Bail stoppt nur das RE-WRITE —
                    # auf einem stickigen Mode-Select (go-e) bleibt der
                    # zuletzt geschriebene Modus trotzdem stehen. Ein
                    # One-shot-Lease-Expiry-Task schreibt nach
                    # COMMAND_LEASE_TTL_S ohne SSE-Event EINMAL den
                    # per-Typ-Safe-Default (deckt „ganzer Backend-Prozess
                    # tot", die Restlücke des Dispatch-Failsafe).
                    self._start_charge_mode_lease_expiry(device_id)
                    return
                held_current = self.state.held_charge_current.get(device_id)
                held_phases = self.state.held_charge_phases.get(device_id)
                if self._charge_mode_already_set(
                    device_id, mode, held_current, held_phases,
                ):
                    # AUTO: the device shows what we commanded — nothing
                    # to re-write (every write may land in flash).
                    await asyncio.sleep(CHARGE_MODE_HOLD_INTERVAL)
                    continue
                await self._apply_charge_mode(
                    device_id, mode, schedule_hold=False,
                    charge_current_a=held_current,
                    charge_phases=held_phases,
                )
                streak = self.state.charge_mode_fail_streak.get(device_id, 0)
                await asyncio.sleep(min(
                    CHARGE_MODE_HOLD_INTERVAL * 2 ** min(streak, 10),
                    CHARGE_MODE_HOLD_MAX_BACKOFF,
                ))
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.exception(
                "charge_mode hold loop for %s crashed", device_id
            )

    def _sync_field_into_data(self, device_id: str, field: str, value: Any) -> None:
        """Mutate `self.data[device_id][field]` and notify CoordinatorEntities.

        The HA switch entities read from `coordinator.data` — we copy the
        dict (DataUpdateCoordinator equality-checks references), update
        the field, and push via `async_set_updated_data` to trigger a
        re-render without waiting for the next refresh tick.
        """
        if self.data is None:
            return
        bucket = self.data.get(device_id)
        if bucket is None or bucket.get(field) == value:
            return
        new_data = dict(self.data)
        new_bucket = dict(bucket)
        new_bucket[field] = value
        new_data[device_id] = new_bucket
        self.async_set_updated_data(new_data)

    # ── Schreibzähler (rein beobachtend) ────────────────────

    def _count_write(self, device_id: str | None, channel: str) -> None:
        """Zählt EINEN Service-Call, der gleich an Home Assistant abgesetzt
        wird, im Tageszähler des Geräts (`state.write_counts`, Kanal =
        Rollenname). Steht unmittelbar vor jedem `services.async_call`
        dieses Moduls — was ein Idempotenz-Guard, der Circuit-Breaker oder
        ein Budget vorher abfängt, kommt hier nie an. Ein Call, der danach
        eine Exception wirft, bleibt gezählt: er wurde abgesetzt.

        Rein beobachtend: entscheidet nichts und darf nie einen Write
        verhindern — ein Fehler im Zähler wird geschluckt."""
        if not device_id:
            return
        try:
            self.state.count_write(
                device_id, channel, datetime.now(_BERLIN).date().isoformat(),
            )
        except Exception:  # der Zähler darf keinen Write kosten
            _LOGGER.debug("write counter failed for %s/%s", device_id, channel)

    def _count_regulator_action(self, device_id: str, key: str) -> None:
        """Zählt eine geschriebene Aktion des lokalen PV-Reglers der
        Wallbox (`starts` / `current_changes`). Gleiche Zusage wie
        `_count_write`: rein beobachtend, nie ein Fehlerpfad."""
        try:
            self.state.count_regulator_action(
                device_id, key, datetime.now(_BERLIN).date().isoformat(),
            )
        except Exception:
            _LOGGER.debug("regulator counter failed for %s/%s", device_id, key)

    # ── Tagesbudget der Wertwechsel ──────────────────────────

    def _note_change(self, device_id: str | None, channel: str, value: Any) -> None:
        """Steht vor dem `_count_write` eines Budget-Kanals: zählt den
        Write als Wertwechsel (`<kanal>_changes`), wenn `value` nicht der
        zuletzt auf diesem Kanal geschriebene Wert ist. Das Wiederholen
        desselben Werts zählt nicht. Beim Erreichen des Budgets eine
        WARNING — entschieden wird hier nichts (die Sperre der Wallbox-/
        Akku-Kanäle sitzt in `_budget_gate`), ein Fehler wird geschluckt."""
        if not device_id:
            return
        try:
            key = (device_id, channel)
            text = str(value)
            if self.state.budget_last_value.get(key) == text:
                return
            self.state.budget_last_value[key] = text
            day = datetime.now(_BERLIN).date().isoformat()
            name = channel + WRITE_CHANGES_SUFFIX
            self.state.count_write(device_id, name, day)
            if (
                self.state.write_count(device_id, name, day)
                == WRITE_BUDGET_CHANGES_PER_DAY
            ):
                _LOGGER.warning(
                    "write budget reached for device %s, channel %s: %d "
                    "value changes today.",
                    device_id, channel, WRITE_BUDGET_CHANGES_PER_DAY,
                )
        except Exception:  # das Budget-Zählen darf keinen Write kosten
            _LOGGER.debug("change counter failed for %s/%s", device_id, channel)

    def _budget_gate(
        self, device_id: str, channel: str, value: Any, safe_value: str | None,
    ) -> str:
        """Tagesbudget eines sperrenden Kanals (Wallbox-Lademodus,
        Akku-Modus) für einen beabsichtigten Write von `value`:

          * "write" — schreiben wie gewohnt (Budget frei, eine
            Wiederholung, oder der Write führt in den sicheren Zustand);
          * "trip"  — dieser Wechsel überschreitet das Budget: der Kanal
            ist ab jetzt bis Mitternacht gesperrt, der Aufrufer schreibt
            einmal den sicheren Zustand;
          * "blocked" — der Kanal ist heute schon gesperrt.

        Ein Write in den sicheren Zustand wird nie abgewiesen."""
        key = (device_id, channel)
        day = datetime.now(_BERLIN).date().isoformat()
        text = str(value)
        if safe_value is not None and text == str(safe_value):
            return "write"
        if self.state.budget_locked.get(key) == day:
            return "blocked"
        self.state.budget_locked.pop(key, None)
        if self.state.budget_last_value.get(key) == text:
            return "write"
        changes = self.state.write_count(
            device_id, channel + WRITE_CHANGES_SUFFIX, day,
        )
        if changes < WRITE_BUDGET_CHANGES_PER_DAY:
            return "write"
        self.state.budget_locked[key] = day
        try:  # Meldung fürs Backend; darf die Sperre nie kosten
            self.state.count_write(device_id, channel + WRITE_PAUSED_SUFFIX, day)
        except Exception:
            _LOGGER.debug("pause marker failed for %s/%s", device_id, channel)
        _LOGGER.warning(
            "write budget exhausted for device %s, channel %s: %d value "
            "changes today — %s, then no further change until midnight.",
            device_id, channel, changes,
            f"writing the safe state {safe_value!r} once"
            if safe_value is not None else "no safe state mapped",
        )
        return "trip"

    @staticmethod
    def _wallbox_safe_mode(dev: dict[str, Any]) -> str | None:
        """Sicherer Lademodus einer Wallbox bei erschöpftem Budget: Solar,
        ohne gemappten Solar-Modus Sperren; ohne beides keiner."""
        return (
            (dev.get(CONF_CHARGE_MODE_VALUE_SOLAR, "") or "")
            or (dev.get(CONF_CHARGE_MODE_VALUE_LOCK, "") or "")
            or None
        )

    # ── Sicherheitsbündel #135/#136/#140 ────────────────────

    def _write_allowed(self, device_id: str, entity_id: str) -> bool:
        """(#136) Schreib-Circuit-Breaker: harter Zähler je
        (Entity, Stunde). Jeder beabsichtigte Write läuft hier durch —
        über WRITE_BREAKER_MAX_PER_HOUR wird für den Rest der Stunde
        NICHTS mehr auf diese Entity geschrieben, und das Gerät trägt
        den Zustand ans Backend (`write_breaker`-Telemetrie-Flag).
        Ein getrippter Breaker ist IMMER ein Fehlerbild (Mapping/
        Regression), nie Normalbetrieb — der legitime Worst Case
        (ALWAYS-Hold, 15-s-Cadence) liegt bei ~240/h.

        Stempelt zugleich `last_own_write_at[entity_id]` — die
        Referenz, mit der der AUTO-Hold (#140) eigenen Drift von einem
        Nutzer-Eingriff trennt."""
        now = time.time()
        window_start, count = self.state.entity_write_counts.get(
            entity_id, (now, 0)
        )
        if now - window_start >= 3600.0:
            window_start, count = now, 0
        count += 1
        self.state.entity_write_counts[entity_id] = (window_start, count)
        if count > WRITE_BREAKER_MAX_PER_HOUR:
            if count == WRITE_BREAKER_MAX_PER_HOUR + 1:
                _LOGGER.warning(
                    "write breaker TRIPPED for %s (device %s): more than "
                    "%d writes in one hour — pausing all writes to this "
                    "entity until the window rolls over. This is always "
                    "a mapping/regression problem, never normal "
                    "operation.",
                    entity_id, device_id, WRITE_BREAKER_MAX_PER_HOUR,
                )
            self.state.write_breaker_devices[device_id] = now
            return False
        # Write geht durch → ein früher getrippter Breaker dieses
        # Geräts ist erholt (Fenster-Rollover).
        self.state.write_breaker_devices.pop(device_id, None)
        self.state.last_own_write_at[entity_id] = now
        return True

    def _is_setpoint_register(self, device_id: str, entity_id: str) -> bool:
        """(#341) Ist `entity_id` ein Sollwert-Register der WP-Steuerung —
        die Steuer-Entity im Temperatur-Modus oder der ECO-Sollwert einer
        Heizung/eines Warmwassers?"""
        dev = next(
            (d for d in self.devices if d.get(CONF_DEVICE_ID) == device_id),
            None,
        )
        if dev is None or dev.get(CONF_DEVICE_TYPE) not in ECO_SETPOINT_TYPES:
            return False
        eco = (dev.get(CONF_ENTITY_CONTROL_ECO, "") or "").strip()
        if eco and entity_id == eco:
            return True
        return (
            entity_id == (dev.get(CONF_ENTITY_CONTROL, "") or "")
            and any(
                is_temperature_control(
                    entity_id.split(".", 1)[0], dev.get(k, ""),
                )
                for k in (CONF_VALUE_ON, CONF_VALUE_OFF)
            )
        )

    def _is_temperature_setpoint(self, device_id: str, entity_id: str) -> bool:
        """Is `entity_id` a temperature setpoint of a heating / hot-water
        device — a setpoint register of the heat pump's controller, or
        the control entity as a `number` / `input_number`?"""
        if self._is_setpoint_register(device_id, entity_id):
            return True
        dev = next(
            (d for d in self.devices if d.get(CONF_DEVICE_ID) == device_id),
            None,
        )
        return (
            dev is not None
            and dev.get(CONF_DEVICE_TYPE) in ECO_SETPOINT_TYPES
            and entity_id == (dev.get(CONF_ENTITY_CONTROL, "") or "")
            and entity_id.split(".", 1)[0] in ("number", "input_number")
        )

    def _local_override_active(self, device_id: str) -> bool:
        """(#140) True solange die Steuerung dieses Geräts wegen einer
        erkannten manuellen Übersteuerung pausiert ist. Nach Ablauf
        übernimmt der Self-Heal-Loop / der nächste MPC-Tick von
        selbst."""
        until = self.state.local_override_until.get(device_id, 0.0)
        if time.time() < until:
            _LOGGER.debug(
                "local override active for %s (until %.0f) — skipping "
                "write", device_id, until,
            )
            return True
        return False

    def _note_own_value(
        self, entity_id: str, value: Any, *, before: Any = None,
        written: bool = False,
    ) -> None:
        """(#140) Merkt `value` als Wert, den `entity_id` von uns hat —
        nach einem eigenen Write (`written`, dann mit dem Wert `before`,
        den die Entity davor zeigte) oder wenn ein Abgleich ihn schon in
        der Entity vorfindet. Referenz der Fremd-Drift-Erkennung."""
        if value is not None:
            self.state.own_entity_value[entity_id] = str(value)
        if written:
            if before is None:
                self.state.pre_write_value.pop(entity_id, None)
            else:
                self.state.pre_write_value[entity_id] = str(before)

    def _is_foreign_drift(
        self, entity_id: str, actual: Any, domain: str
    ) -> bool:
        """(#140) Abweichung = Nutzer-Eingriff? Nur wenn wir seit
        LOCAL_OVERRIDE_GRACE_S nicht geschrieben haben UND die Entity
        nicht mehr den Wert zeigt, den sie zuletzt von uns hatte (exakte
        Gleichheit). Steht noch unser alter Wert drin, ist nur das
        Kommando weitergezogen (neuer Raum-Sollwert, ECO-
        Spiegel) — das ist ein ausstehender Write, kein Eingriff. Steht
        sie unverändert auf dem Wert von VOR unserem letzten Write, hat
        das Gerät ihn nur noch nicht übernommen (träge Integration, z. B.
        nach einem HA-Neustart) — ebenfalls kein Eingriff (Feld colin
        2026-10-24, nach v3.50.5)."""
        if (
            time.time() - self.state.last_own_write_at.get(entity_id, 0.0)
        ) <= LOCAL_OVERRIDE_GRACE_S:
            return False
        for ref in (
            self.state.own_entity_value.get(entity_id),
            self.state.pre_write_value.get(entity_id),
        ):
            if self._states_match(actual, ref, domain):
                return False
        return True

    def _mark_local_override(
        self, device_id: str, entity_id: str, actual: Any, expected: Any
    ) -> None:
        """(#140) Fremd-Drift im AUTO-Hold = absichtlicher
        Nutzer-Eingriff: Gerät für LOCAL_OVERRIDE_HOLD_S pausieren
        statt den Menschen binnen Sekunden zu überstimmen. Der Zustand
        geht über das `local_override`-Telemetrie-Flag ans Backend
        (/me/health: „Manuelle Bedienung erkannt")."""
        self.state.local_override_until[device_id] = (
            time.time() + LOCAL_OVERRIDE_HOLD_S
        )
        _LOGGER.warning(
            "manual override detected on %s (device %s): state %r "
            "differs from commanded %r and Crowdergy did not write "
            "within the last %ds — pausing control of this device for "
            "%d min, then resuming automatically.",
            entity_id, device_id, actual, expected,
            LOCAL_OVERRIDE_GRACE_S, LOCAL_OVERRIDE_HOLD_S // 60,
        )

    def _clamp_write_value(
        self,
        entity_id: str,
        domain: str,
        value: float,
        *,
        warn: bool = True,
        device_id: str | None = None,
    ) -> float:
        """(#135) Defense-in-depth: JEDER numerische Write wird gegen
        die Grenzen der ZIEL-Entity geklemmt (climate/water_heater:
        `min_temp`/`max_temp`; number/input_number: `min`/`max`). Der
        Config-Flow begrenzt nur, was der Nutzer EINTRÄGT — nicht, was
        der Solver BERECHNET; beide Wege brauchen denselben Clamp.
        Ein Clamp ist immer ein Mapping-/Grenzen-Fehler und loggt
        deshalb WARNING (nie Normalfall)."""
        state = self.hass.states.get(entity_id)
        if state is None:
            return value
        if domain in ("climate", "water_heater"):
            lo_raw = state.attributes.get("min_temp")
            hi_raw = state.attributes.get("max_temp")
        elif domain in ("number", "input_number"):
            lo_raw = state.attributes.get("min")
            hi_raw = state.attributes.get("max")
        else:
            return value
        clamped = value
        try:
            if hi_raw is not None and clamped > float(hi_raw):
                clamped = float(hi_raw)
            if lo_raw is not None and clamped < float(lo_raw):
                clamped = float(lo_raw)
        except (TypeError, ValueError):
            return value
        if clamped != value:
            if warn:
                _LOGGER.warning(
                    "write clamp: %s commanded %.1f but entity limits are "
                    "[%s, %s] — writing %.1f instead. A clamp is always a "
                    "mapping/limit mismatch, check the device mapping.",
                    entity_id, value, lo_raw, hi_raw, clamped,
                )
            # (#152) Ein Clamp ist ein KONFIGURATIONSFEHLER, kein
            # Betriebszustand: der kommandierte Wert kann das Geraet nie
            # erreichen. Bisher stand das nur in einer Log-Zeile, die
            # niemand liest — jetzt geht es als Zustand ans Backend.
            if device_id is not None:
                self.state.value_rejected_devices[device_id] = time.time()
        elif device_id is not None:
            self.state.value_rejected_devices.pop(device_id, None)
        return clamped

    async def _apply_device_state(self, device_id: str, on: bool) -> None:
        """Write the user-configured entity_control to value_on / value_off.

        Looks up the device's `entity_control` + `value_on` / `value_off`
        from the config entry, dispatches the right HA service via
        `_write_entity_control`, and kicks off the hold loop that
        guards against auto-revert. No-ops cleanly if anything's
        missing so a partial / new-style config can't crash the
        coordinator.

        zentrales Remote-Control-Consent-Gate.
        Jeder Caller ist cloud-getrieben (SSE-Dispatch, State-Resync,
        Hold-Self-Heal) — siehe `_remote_control_allowed`-Docstring.
        """
        if not self._remote_control_allowed("_apply_device_state"):
            return
        # (#140) Pausiert nach erkanntem Nutzer-Eingriff — kein Write,
        # kein neuer Hold, bis die Pause abläuft.
        if self._local_override_active(device_id):
            return
        dev = next(
            (d for d in self.devices if d.get(CONF_DEVICE_ID) == device_id),
            None,
        )
        if dev is None:
            return
        entity_id = dev.get(CONF_ENTITY_CONTROL, "") or ""
        if not entity_id:
            _LOGGER.debug(
                "Device %s has no entity_control mapped — Crowdergy can't switch it yet",
                device_id,
            )
            return
        domain = entity_id.split(".", 1)[0]
        raw_value = self._effective_control_value(
            device_id, entity_id,
            dev.get(CONF_VALUE_ON if on else CONF_VALUE_OFF, ""), on,
        )

        # v3.6.4: bei climate.* teilen heat- und cool-Pfad dieselbe
        # Entity. Wenn cool-side gerade live ist (cool_on=True), dann
        # darf die heat-side hier KEIN "off" mehr schreiben — das war
        # der „AC geht nach 2 Sek aus"-Bug: Backend emittiert is_on=False
        # (oft als initial-frame für dieses Device, _on_state war None)
        # nach dem cool-Tick, _apply_device_state(False) findet expected=
        # "off" vs actual="cool" → schreibt "off" → AC aus.
        if (
            domain == "climate"
            and not on
            and self.state.cool_state.get(device_id, False)
        ):
            _LOGGER.debug(
                "skip heat-off write for %s: cool_on=True owns climate entity",
                device_id,
            )
            self._cancel_hold(device_id)
            return

        # v3.6.3: idempotent guard — wenn die Entity schon im commanded
        # state sitzt, nicht nochmal schreiben. Heat-Pumpen tolerieren
        # redundante Service-Calls, aber Split-AC's piepen bei jedem
        # set_hvac_mode-Call. Drift-Repair übernimmt der Hold-Loop nach
        # HOLD_INITIAL_DELAY falls actual doch noch != expected ist.
        expected = self._expected_state_value(
            raw_value, on, domain, entity_id,
        )
        actual = self._control_actual_state(entity_id, domain, raw_value)
        if expected is not None and self._states_match(actual, expected, domain):
            self._note_own_value(entity_id, expected)
            # Der Komfort-Sollwert steht schon — der ECO-Sollwert kann
            # trotzdem abweichen (eigene Idempotenz im Helper).
            await self._sync_eco_setpoint(device_id, raw_value, on)
            self._start_hold(device_id, entity_id, raw_value, domain, on)
            return

        await self._write_entity_control(
            entity_id, domain, raw_value, on, verbose=True,
            device_id=device_id,
        )
        await self._sync_eco_setpoint(device_id, raw_value, on)

        # After the initial write, kick off (or replace) the hold loop
        # that handles devices reverting their entity_control value
        # back to a default — Kostal-style auto-reset Modbus registers,
        # some OCPP-wallbox transaction timeouts, etc.
        self._start_hold(device_id, entity_id, raw_value, domain, on)

    async def _apply_cool_state(self, device_id: str, cool_on: bool) -> None:
        """Schreibt den Kühl-State für ein heating-Device. Drei
        Dispatch-Patterns nach Priorität:

          1. Dedicated `entity_cool_control` configured → write
             `value_cool_on` / `value_cool_off` against it (mirror of
             the heating-side _apply_device_state path).
          2. No `entity_cool_control` AND the heating-side
             `entity_control` is a `climate.*` entity → call
             `climate.set_hvac_mode("cool")` or `"off"` against it
             (single HA entity handles both modes).
          3. Otherwise: skip — the device isn't actually wired for
             cooling at the HA layer, log debug and move on.

        CN-1: zentrales Consent-Gate, alle Caller cloud-getrieben
        (SSE-Dispatch, State-Resync) — siehe `_remote_control_allowed`.
        """
        if not self._remote_control_allowed("_apply_cool_state"):
            return
        if self._local_override_active(device_id):  # (#140)
            return
        dev = next(
            (d for d in self.devices if d.get(CONF_DEVICE_ID) == device_id),
            None,
        )
        if dev is None:
            return
        cool_entity = dev.get(CONF_ENTITY_COOL_CONTROL, "") or ""
        if cool_entity:
            domain = cool_entity.split(".", 1)[0]
            raw_value = dev.get(
                CONF_VALUE_COOL_ON if cool_on else CONF_VALUE_COOL_OFF, ""
            )
            await self._write_entity_control(
                cool_entity, domain, raw_value, cool_on, verbose=True,
                device_id=device_id, channel=WRITE_CHANNEL_COOL_CONTROL,
            )
            return
        # Climate-domain single-entity fallback: heating and cooling
        # share the same `entity_control`, and the connector
        # translates the mode via `climate.set_hvac_mode`.
        heat_entity = dev.get(CONF_ENTITY_CONTROL, "") or ""
        if heat_entity.startswith("climate."):
            # v3.6.4: symmetrisch zur heat-side: cool→off darf die
            # entity nicht überschreiben wenn heat-side gerade live ist
            # (is_on=True). Würde sonst die heat-Mode beim cool_on=False
            # SSE-Frame nach "off" zwingen statt heat sauber zu
            # übernehmen.
            if (
                not cool_on
                and self.state.on_state.get(device_id, False)
            ):
                _LOGGER.debug(
                    "skip cool-off write for %s: is_on=True owns climate entity",
                    device_id,
                )
                return
            mode = "cool" if cool_on else "off"
            # v3.6.3: bei climate.* teilen Heat- und Cool-Seite dieselbe
            # Entity. Der Heat-Side-Hold-Loop hätte sonst seinen
            # raw_value (= value_off bei is_on=False) alle 30s gegen
            # unser "cool" gesetzt — Endlos-Pingpong + Piep-Bestätigung
            # bei jeder Klimaanlage. Beim Cool-Flip kapern wir die
            # Mode-Hoheit: bisherigen Heat-Hold canceln, kein neuer
            # Cool-Hold (set_hvac_mode ist sticky, Drift-Repair übernimmt
            # die nächste Solver-Tick falls nötig). Beim Cool-Off-Flip
            # startet `_apply_device_state` automatisch wieder eine
            # Heat-Hold falls is_on=True.
            self._cancel_hold(device_id)
            # v3.5.1: war fälschlich auf .warning gesetzt → tauchte als
            # „Fehler" in HA's Protokoll auf obwohl es eine normale
            # Operation ist. Jetzt auf .debug damit's nur bei aktivem
            # Debug-Logging sichtbar wird.
            _LOGGER.debug(
                "set_hvac_mode: %s → %s (cool side)", heat_entity, mode,
            )
            # v3.6.3: idempotent — wenn der climate-Mode schon stimmt,
            # nicht nochmal schreiben (sonst piept die AC bei jedem
            # SSE-Echo / Re-Tick). Drift-Repair kommt von der nächsten
            # backend-decision, nicht von redundanten Re-Asserts hier.
            actual = self._read_current_state(heat_entity)
            if actual == mode:
                return
            if not self._write_allowed(device_id, heat_entity):  # (#136)
                return
            try:
                # Der Kühl-Modus geht auf die Steuer-Entity selbst.
                self._note_change(device_id, WRITE_CHANNEL_CONTROL, mode)
                self._count_write(device_id, WRITE_CHANNEL_CONTROL)
                await self.hass.services.async_call(
                    "climate", "set_hvac_mode",
                    {"entity_id": heat_entity, "hvac_mode": mode},
                    blocking=True,
                )
            except Exception as err:
                _LOGGER.exception(
                    "set_hvac_mode failed for %s: %s", heat_entity, err,
                )
            return
        _LOGGER.debug(
            "Device %s flipped cool_on but has no cooling entity "
            "(entity_cool_control empty, entity_control not climate.*)",
            device_id,
        )

    async def _apply_battery_setpoint(
        self, device_id: str, mode: str, setpoint_kw: float,
        *, regulator: str | None = None,
    ) -> bool:
        """Phase 3 Option D: Battery-Dispatch via 2 HA-
        Entities — Lademodus-Select (Aktiv/Passiv) + Power-Setpoint-
        Number (signed Watts, + = laden, − = entladen).

        Dispatch-Pfade:
          * mode == "passive"  → schreibe value_battery_mode_passive an
            entity_battery_mode. KEIN Power-Write — HA-Automation hält
            den Setpoint nicht mehr, WR übernimmt PV-Native-Priority.
          * mode != "passive"  → schreibe Setpoint (in Watts) an
            entity_battery_power_setpoint, dann value_battery_mode_active
            an entity_battery_mode. HA-Automation hält den Setpoint.

        Vorzeichen: solver-intern + = laden. Wenn der User
        `battery_setpoint_invert_sign` aktiviert hat (umgekehrter WR),
        multipliziert der Connector mit −1.

        Idempotent: skip write wenn HA-State bereits gleich (Mode-
        Select + Setpoint-Toleranz ±10 W).

        CN-1: zentrales Consent-Gate, alle Caller cloud-getrieben
        (SSE command-Frame, AI-off-Übergabe aus dem SSE-Dispatch) —
        siehe `_remote_control_allowed`.

        `regulator` ("pv_follow" / "load_follow"): der Aufruf stammt aus
        dem Nachregeln eines lokalen Reglers, nicht aus einem
        Solver-Kommando. Ändert nichts am Schreiben — ein Setpoint-Write
        wird nur zusätzlich im Teil-Zähler des Reglers gezählt.

        Returns True, wenn der Zielzustand steht (geschrieben oder schon
        da), sonst False (backend#401: der PV-Regler wiederholt dann).
        """
        if not self._remote_control_allowed("_apply_battery_setpoint"):
            return False
        dev = next(
            (d for d in self.devices if d.get(CONF_DEVICE_ID) == device_id),
            None,
        )
        if dev is None:
            return False
        mode_entity = dev.get(CONF_ENTITY_BATTERY_MODE, "") or ""
        active_val = dev.get(CONF_VALUE_BATTERY_MODE_ACTIVE, "") or ""
        passive_val = dev.get(CONF_VALUE_BATTERY_MODE_PASSIVE, "") or ""
        setpoint_entity = dev.get(CONF_ENTITY_BATTERY_POWER_SETPOINT, "") or ""
        invert = bool(dev.get(CONF_BATTERY_SETPOINT_INVERT_SIGN, False))

        if not mode_entity or not active_val or not passive_val:
            _LOGGER.debug(
                "Battery %s: mode-entity / mode-values nicht gemapped — skip",
                device_id,
            )
            return False

        # Tagesbudget der Moduswechsel: der Wechsel nach Aktiv über dem
        # Budget wird durch einen Write nach Passiv ersetzt; danach
        # bleibt der Akku bis Mitternacht passiv.
        # Mit AI aus kommt hier nur ein Hand-Befehl an — der geht immer.
        gate = "write" if self._ai_off(device_id) else self._budget_gate(
            device_id, WRITE_CHANNEL_BATTERY_MODE,
            passive_val if mode == "passive" else active_val, passive_val,
        )
        if gate != "write":
            if gate == "trip":
                self._stop_battery_pv_follow(device_id, reason="Tagesbudget")
                self._stop_battery_load_follow(device_id, reason="Tagesbudget")
                await self._apply_battery_setpoint(device_id, "passive", 0.0)
            return False

        if not self._write_allowed(device_id, mode_entity):  # (#136)
            return False

        if mode == "passive":
            current_mode = self._read_current_state(mode_entity)
            if current_mode != passive_val:
                _LOGGER.info(
                    "Battery %s passive: %s → %s",
                    device_id, current_mode, passive_val,
                )
                try:
                    self._note_change(
                        device_id, WRITE_CHANNEL_BATTERY_MODE, passive_val,
                    )
                    self._count_write(device_id, WRITE_CHANNEL_BATTERY_MODE)
                    await self.hass.services.async_call(
                        mode_entity.split(".", 1)[0], "select_option",
                        {"entity_id": mode_entity, "option": passive_val},
                        blocking=True,
                    )
                except Exception as err:
                    _LOGGER.exception(
                        "Battery passive-write failed for %s: %s",
                        mode_entity, err,
                    )
                    return False
            return True

        # Aktiv-Pfad: Setpoint berechnen + schreiben, dann Mode aktivieren.
        target_w = float(setpoint_kw) * 1000.0
        if invert:
            target_w = -target_w
        if setpoint_entity:
            # (#135) Setpoint gegen die Grenzen der Number-Entity
            # klemmen — der Solver kennt das WR-Rating nur als
            # gelernten Wert, das Datenblatt der Entity gewinnt.
            target_w = self._clamp_write_value(
                setpoint_entity, setpoint_entity.split(".", 1)[0], target_w,
            )
        if setpoint_entity:
            actual_raw = self._read_current_state(setpoint_entity)
            should_write = True
            if actual_raw is not None:
                try:
                    if abs(float(actual_raw) - target_w) <= 10.0:
                        should_write = False
                except (ValueError, TypeError):
                    pass
            if should_write:
                _LOGGER.info(
                    "Battery %s setpoint %s → %.0f W (mode=%s, invert=%s)",
                    device_id, setpoint_entity, target_w, mode, invert,
                )
                try:
                    if regulator in BATTERY_SETPOINT_REGULATOR_CHANNELS:
                        self._count_write(
                            device_id,
                            BATTERY_SETPOINT_REGULATOR_CHANNELS[regulator],
                        )
                    self._count_write(device_id, WRITE_CHANNEL_BATTERY_SETPOINT)
                    await self.hass.services.async_call(
                        setpoint_entity.split(".", 1)[0], "set_value",
                        {"entity_id": setpoint_entity, "value": target_w},
                        blocking=True,
                    )
                except Exception as err:
                    _LOGGER.error(
                        "Battery setpoint-write FAILED for %s: %s — "
                        "skipping subsequent mode-switch to %s damit "
                        "der Inverter nicht mit alt/null-Setpoint auf "
                        "Aktiv läuft (Cluster B Connector 2026-06-09).",
                        setpoint_entity, err, active_val,
                    )
                    return False

        # Mode-Select zuletzt setzen — sodass der Setpoint schon
        # geschrieben ist wenn HA's Automation auf "Aktiv" reagiert.
        current_mode = self._read_current_state(mode_entity)
        if current_mode != active_val:
            _LOGGER.info(
                "Battery %s mode: %s → %s",
                device_id, current_mode, active_val,
            )
            try:
                self._note_change(
                    device_id, WRITE_CHANNEL_BATTERY_MODE, active_val,
                )
                self._count_write(device_id, WRITE_CHANNEL_BATTERY_MODE)
                await self.hass.services.async_call(
                    mode_entity.split(".", 1)[0], "select_option",
                    {"entity_id": mode_entity, "option": active_val},
                    blocking=True,
                )
            except Exception as err:
                _LOGGER.exception(
                    "Battery active-mode-write failed for %s: %s",
                    mode_entity, err,
                )
                return False
        return True

    def _room_setpoint_entity(self, device_id: str) -> str:
        """(#341) Steuer-Entity, die einen Raum-Sollwert annimmt: die
        `entity_control` des Geräts, wenn sie im Temperatur-Modus fährt
        (climate/water_heater mit numerischen value_on/value_off).
        Sonst leer — ein Schalter oder Modus-Select kennt keinen
        Sollwert, das Gerät bleibt dann beim An/Aus."""
        dev = next(
            (d for d in self.devices if d.get(CONF_DEVICE_ID) == device_id),
            None,
        )
        if dev is None:
            return ""
        control_entity = dev.get(CONF_ENTITY_CONTROL, "") or ""
        if not control_entity:
            return ""
        domain = control_entity.split(".", 1)[0]
        if not any(
            is_temperature_control(domain, dev.get(k, ""))
            for k in (CONF_VALUE_ON, CONF_VALUE_OFF)
        ):
            return ""
        return control_entity

    def _note_room_setpoint(self, device_id: str, temperature_c: float) -> bool:
        """(#341) Merkt den Raum-Sollwert als kommandierten AN-Wert der
        Steuer-Entity (nach Clamp auf ihre Grenzen). Hold, Idempotenz,
        Übersteuerungs-Erkennung, ECO-Spiegel und Wirkungs-Kontrolle
        vergleichen ab jetzt gegen ihn statt gegen value_on. Gilt nur für
        den laufenden Heizlauf; ein is_on-Wechsel verwirft ihn. False,
        wenn die Steuer-Entity keinen Sollwert annimmt."""
        control_entity = self._room_setpoint_entity(device_id)
        if not control_entity:
            return False
        domain = control_entity.split(".", 1)[0]
        value = self._clamp_write_value(
            control_entity, domain, float(temperature_c), warn=False,
        )
        self.state.room_setpoint_control[device_id] = (
            True, control_entity, value,
        )
        return True

    def _effective_control_value(
        self, device_id: str, entity_id: str, raw_value: Any, on: bool,
    ) -> Any:
        """Wert, den die Steuer-Entity für `on` halten soll: im AN-Zustand
        der gemerkte Raum-Sollwert (#341), wenn er für diese Entity gilt
        und sie im Temperatur-Modus fährt; sonst der konfigurierte
        value_on/value_off."""
        rec = self.state.room_setpoint_control.get(device_id)
        if rec is None:
            return raw_value
        rec_on, rec_entity, rec_value = rec
        if rec_entity != entity_id or rec_on is not on:
            return raw_value
        if not is_temperature_control(entity_id.split(".", 1)[0], raw_value):
            return raw_value
        return rec_value

    async def _apply_room_setpoint(
        self, device_id: str, temperature_c: float
    ) -> None:
        """(#341) Neuer Raum-Sollwert während eines Heizlaufs: merken und
        über den normalen AN-Pfad schreiben (`_apply_device_state(True)`:
        Consent, AI-aus, Übersteuerungs-Pause, Clamp, Idempotenz,
        ECO-Spiegel, Hold). Kommt er, während das Gerät AUS steht, wird
        er ignoriert — AUS ist immer value_off.

        Den Vorlauf schreibt der Connector nie: den regelt die WP nach
        ihrer Heizkurve, der Raum-Sollwert verschiebt nur deren
        Bezugspunkt."""
        if not self._remote_control_allowed("_apply_room_setpoint"):
            return
        # (#350) Der Sollwert kommt nur vom Solver — mit AI aus nie.
        if self._ai_off(device_id):
            return
        if self.state.on_state.get(device_id) is not True:
            return
        if not self._note_room_setpoint(device_id, temperature_c):
            _LOGGER.debug(
                "room setpoint for %s ignored: control entity takes no "
                "temperature setpoint", device_id,
            )
            return
        await self._apply_device_state(device_id, True)

    async def _write_entity_control(
        self,
        entity_id: str,
        domain: str,
        raw_value: Any,
        on: bool,
        *,
        verbose: bool,
        device_id: str | None = None,
        channel: str = WRITE_CHANNEL_CONTROL,
    ) -> None:
        """Single domain-dispatched write to a HA entity_control entity.
        Shared by the apply-on-transition path (`_apply_device_state`,
        `verbose=True`) and the hold-loop rewrite (`_hold_loop`,
        `verbose=False`).

        `verbose=True` surfaces WARNING-level breadcrumbs for missing
        config / unsupported domains so the user notices a misconfig
        on first toggle. The hold path stays quiet — the same issue
        would otherwise log every HOLD_POLL_INTERVAL.

        `device_id`: schaltet den Schreib-Circuit-
        Breaker scharf (Zähler je Entity/Stunde) und stempelt den
        eigenen Write für die #140-Übersteuerungs-Erkennung. Alle
        Produktions-Caller reichen ihn durch.

        `channel`: Kanal des Schreibzählers für diesen Slot (`control`,
        für die eigene Kühl-Entity `cool_control`) — rein beobachtend.
        """
        if device_id is not None and not self._write_allowed(
            device_id, entity_id
        ):
            return
        if device_id is not None:
            # (#152) Merken, was wir WIRKLICH kommandiert haben (nach
            # Clamp) — Bezugsgroesse fuer den Wirkungs-Vergleich gegen
            # den vom Geraet gefahrenen Sollwert.
            self.state.last_written_value[device_id] = (
                self._expected_state_value(raw_value, on, domain, entity_id)
            )
            self._note_own_value(
                entity_id, self.state.last_written_value[device_id],
                before=self._control_actual_state(entity_id, domain, raw_value),
                written=True,
            )
        try:
            if domain in ("switch", "input_boolean", "light", "fan"):
                # Bool-style entities: on/off is implicit (turn_on /
                # turn_off services). Honour any configured value_on /
                # value_off string only as an override — empty string is
                # fine and just maps to the natural on/off semantic.
                if raw_value in ("", None):
                    service = "turn_on" if on else "turn_off"
                else:
                    want_on = str(raw_value).lower() in (
                        "on", "true", "1", "yes", "an",
                    )
                    service = "turn_on" if want_on else "turn_off"
                self._note_change(device_id, channel, service)
                self._count_write(device_id, channel)
                await self.hass.services.async_call(
                    domain, service, {"entity_id": entity_id}, blocking=True,
                )
                return
            # All non-binary domains below need an explicit value.
            if raw_value in ("", None):
                if verbose:
                    _LOGGER.warning(
                        "%s has no value_%s configured — skipping HA write",
                        entity_id, "on" if on else "off",
                    )
                return
            if domain in ("number", "input_number"):
                # (#135) gegen die Entity-Grenzen klemmen — der
                # Config-Flow begrenzt nur die EINGABE, nicht was
                # berechnet/konfiguriert ankommt.
                number_value = self._clamp_write_value(
                    entity_id, domain, float(raw_value),
                    device_id=device_id,
                )
                self._note_change(device_id, channel, number_value)
                self._count_write(device_id, channel)
                await self.hass.services.async_call(
                    domain, "set_value",
                    {"entity_id": entity_id, "value": number_value},
                    blocking=True,
                )
            elif domain in ("select", "input_select"):
                self._note_change(device_id, channel, raw_value)
                self._count_write(device_id, channel)
                await self.hass.services.async_call(
                    domain, "select_option",
                    {"entity_id": entity_id, "option": str(raw_value)},
                    blocking=True,
                )
            elif domain in ("climate", "water_heater"):
                if is_temperature_control(domain, raw_value):
                    # Temperatur-Modus (WP min/max, 2026-07-02): numerische
                    # value_on / value_off sind ZIEL-Temperaturen — AN
                    # schreibt die Maximal-, AUS die Minimaltemperatur via
                    # set_temperature. Die WP entscheidet Laufzeit/Takten
                    # selbst; es gibt in diesem Modus KEIN hartes
                    # set_hvac_mode("off") / set_operation_mode("off").
                    # (#135) min_temp/max_temp der Entity gewinnen über
                    # den konfigurierten Zielwert.
                    temperature = self._clamp_write_value(
                        entity_id, domain, float(raw_value),
                        device_id=device_id,
                    )
                    self._note_change(device_id, channel, temperature)
                    self._count_write(device_id, channel)
                    await self.hass.services.async_call(
                        domain, "set_temperature",
                        {"entity_id": entity_id, "temperature": temperature},
                        blocking=True,
                    )
                elif domain == "climate":
                    self._note_change(device_id, channel, raw_value)
                    self._count_write(device_id, channel)
                    await self.hass.services.async_call(
                        domain, "set_hvac_mode",
                        {"entity_id": entity_id, "hvac_mode": str(raw_value)},
                        blocking=True,
                    )
                else:
                    # HA's water_heater integration uses set_operation_mode
                    # with operation_mode parameter (vs climate's hvac_mode).
                    # Typical operation_modes are "eco" / "performance" /
                    # "electric" / "off" — the user maps these via
                    # value_on / value_off in the device_values step just
                    # like with climate.
                    self._note_change(device_id, channel, raw_value)
                    self._count_write(device_id, channel)
                    await self.hass.services.async_call(
                        domain, "set_operation_mode",
                        {"entity_id": entity_id, "operation_mode": str(raw_value)},
                        blocking=True,
                    )
            elif verbose:
                _LOGGER.warning(
                    "Unsupported entity_control domain %s for %s",
                    domain, entity_id,
                )
        except (ValueError, TypeError) as err:
            if verbose:
                _LOGGER.warning(
                    "Bad value_%s=%r for %s (%s) — %s",
                    "on" if on else "off", raw_value, entity_id, domain, err,
                )
        except Exception as err:
            if verbose:
                _LOGGER.exception("entity_control write failed: %s", err)
            else:
                _LOGGER.warning("hold re-apply failed for %s: %s", entity_id, err)

    # ── ECO-Sollwert mitschreiben (heating/warmwater) ─────────────────

    async def _sync_eco_setpoint(
        self,
        device_id: str,
        raw_value: Any,
        on: bool,
        *,
        hold_mode: str | None = None,
        verbose: bool = True,
    ) -> bool:
        """Spiegelt die Ziel-Temperatur von `entity_control` auf den
        optionalen ECO-Sollwert (`entity_control_eco`).

        WPs im Programmbetrieb halten je nach Zeitfenster den Komfort-
        ODER den ECO-Sollwert; wer nur einen schreibt, steuert im anderen
        Fenster ins Leere. Deshalb geht JEDER Wert, den wir nach
        `entity_control` schreiben, auch hierher — gerufen aus
        `_apply_device_state` (SSE, Resync, Self-Heal, AI-Off-Übergabe)
        und aus jedem `_hold_loop`-Tick.

        Eigene Einheit aus Clamp + Vergleich (Grenzen DIESER Entity),
        eigener Circuit-Breaker-Zähler, eigene Eigen-Write-Uhr. Geschrieben
        wird nur bei Abweichung — auch im ALWAYS-Hold (der Blind-Rewrite
        gilt der Primär-Entity; ein WP-Parameter wird nicht im 30-s-Takt
        neu gesetzt).

        Übersteuerung: Fremd-Drift am ECO-Sollwert ohne eigenen Write in
        `LOCAL_OVERRIDE_GRACE_S` zählt im AUTO-Hold als Nutzer-Eingriff
        (Gerät pausiert, wie am Komfort-Sollwert) — wir überstimmen den
        Menschen nicht an einem Register, das er bewusst verstellt hat.
        Außerhalb des AUTO-Holds wird nur repariert.

        `last_written_value` und `control_value_rejected` bleiben bewusst
        an der Primär-Entity: sie beschreiben DEN Befehl, nicht seinen
        Spiegel (sonst flackerten sie zwischen zwei Entities).

        Gibt False zurück, wenn eine Übersteuerung erkannt wurde (der
        Hold-Loop endet dann), sonst True.
        """
        dev = next(
            (d for d in self.devices if d.get(CONF_DEVICE_ID) == device_id),
            None,
        )
        if dev is None or dev.get(CONF_DEVICE_TYPE) not in ECO_SETPOINT_TYPES:
            return True
        eco_entity = (dev.get(CONF_ENTITY_CONTROL_ECO, "") or "").strip()
        if not eco_entity:
            return True
        # Defense-in-depth: der Hold-Loop prüft Consent nicht selbst.
        if not self._remote_control_allowed("eco-setpoint"):
            return True
        target = temperature_control_value(raw_value)
        if target is None:
            # Schalter/Modus-Strings: es gibt keine Ziel-Temperatur zu
            # spiegeln.
            if verbose:
                _LOGGER.debug(
                    "eco setpoint %s: value_%s=%r is not a temperature — "
                    "nothing to mirror", eco_entity,
                    "on" if on else "off", raw_value,
                )
            return True
        domain = eco_entity.split(".", 1)[0]
        if domain not in ("number", "input_number", "climate", "water_heater"):
            if verbose:
                _LOGGER.warning(
                    "Unsupported eco setpoint domain %s for %s", domain,
                    eco_entity,
                )
            return True
        expected = self._expected_state_value(raw_value, on, domain, eco_entity)
        actual = self._control_actual_state(eco_entity, domain, raw_value)
        if self._states_match(actual, expected, domain):
            self._note_own_value(eco_entity, expected)
            return True
        if (
            hold_mode == ENTITY_CONTROL_HOLD_AUTO
            and actual is not None
            and self._is_foreign_drift(eco_entity, actual, domain)
        ):
            self._mark_local_override(device_id, eco_entity, actual, expected)
            return False
        if not self._write_allowed(device_id, eco_entity):  # (#136)
            return True
        # (#135) eigener Clamp gegen die Grenzen der ECO-Entity (WARNING);
        # bewusst ohne device_id — `control_value_rejected` gehört der
        # Primär-Entity.
        value = self._clamp_write_value(eco_entity, domain, target)
        if domain in ("number", "input_number"):
            service, data = "set_value", {"entity_id": eco_entity, "value": value}
        else:
            service, data = (
                "set_temperature",
                {"entity_id": eco_entity, "temperature": value},
            )
        if hold_mode is not None and actual is not None:
            _LOGGER.info(
                "hold: eco setpoint %s drifted (%r → %r), re-writing",
                eco_entity, expected, actual,
            )
        self._note_own_value(eco_entity, value, before=actual, written=True)
        try:
            self._note_change(device_id, WRITE_CHANNEL_ECO, value)
            self._count_write(device_id, WRITE_CHANNEL_ECO)
            await self.hass.services.async_call(
                domain, service, data, blocking=True,
            )
        except Exception as err:
            _LOGGER.warning("eco setpoint write failed for %s: %s", eco_entity, err)
        return True

    # ── entity_control hold loop ────────────────────────────────────────

    def _start_hold(
        self,
        device_id: str,
        entity_id: str,
        raw_value: Any,
        domain: str,
        on: bool,
    ) -> None:
        """Start (or replace) a hold-loop for this device.

        Cancels any existing loop for the device first — the latest
        `_apply_device_state` is the source of truth.
        """
        existing = self.state.hold_tasks.pop(device_id, None)
        if existing is not None and not existing.done():
            existing.cancel()

        dev = next(
            (d for d in self.devices if d.get(CONF_DEVICE_ID) == device_id),
            None,
        )
        if dev is None:
            return
        # Hold-Mode-Semantik (v3.6.3+):
        #   * NEVER  → kein Loop, sofortiges Return.
        #   * AUTO   → smart: nur re-write bei Drift (Default). Stoppt
        #     piepende Re-Asserts bei climate.* Devices.
        #   * ALWAYS → blind re-write jeden Tick. Für "schwarze" Devices
        #     wo der HA-State nicht zuverlässig reflektiert was am Gerät
        #     passiert (Kostal Modbus Auto-Reset etc.).
        mode = dev.get(CONF_ENTITY_CONTROL_HOLD) or ENTITY_CONTROL_HOLD_AUTO
        if mode == ENTITY_CONTROL_HOLD_NEVER:
            return

        # Cluster B Connector (2026-06-09, Review #11): Background-Task
        # bei HA registrieren statt naked asyncio.create_task. Vorher
        # wusste HA's Task-Tracker nichts von diesen Tasks → bei
        # Shutdown-Edge-Cases (Exception in async_shutdown vorm Cancel)
        # blieben sie als Orphan-Tasks im Loop. SSE/Heartbeat nutzen
        # das Pattern schon — Symmetrie war hier nur noch nicht da.
        self.state.hold_tasks[device_id] = self.hass.async_create_background_task(
            self._hold_loop(device_id, entity_id, raw_value, domain, on, mode),
            name=f"theothergas_entity_hold_{device_id}",
        )

    def _cancel_hold(self, device_id: str) -> None:
        task = self.state.hold_tasks.pop(device_id, None)
        if task is not None and not task.done():
            task.cancel()

    async def _hold_loop(
        self,
        device_id: str,
        entity_id: str,
        raw_value: Any,
        domain: str,
        on: bool,
        hold_mode: str,
    ) -> None:
        """Keep entity_control sticking to its commanded value.

        Hold-Mode-Semantik (v3.6.3+):
          * `NEVER`  → kein Loop (in `_start_hold` gefiltert)
          * `AUTO`   → smart: nur re-write wenn `actual != expected`
            (Drift-Repair). Default seit v3.6.3. Verhindert blindes
            Bombardieren von Devices die einen state korrekt halten —
            insbesondere `climate.set_hvac_mode` piept bei jeder
            Klimaanlage, redundante Re-Asserts müssen weg.
          * `ALWAYS` → blind re-write jeden Tick. Für „schwarze"
            Devices wo der HA-state nicht zuverlässig reflektiert was
            wirklich am Gerät passiert (Kostal Modbus etc. — Register
            auto-reset ohne dass HA es als state-change sieht).

        Bails out if Crowdergize gets switched off (the `_cancel_hold`
        path covers that) or on coordinator shutdown.
        """
        try:
            # Initial delay gives the apply call's effect time to
            # propagate before the first rewrite (avoids a duplicate
            # service call back-to-back).
            await asyncio.sleep(HOLD_INITIAL_DELAY)
            # AUTO: consecutive re-writes the entity did not take over.
            unheld = 0
            while True:
                if not self.state.active_state.get(device_id, False):
                    return
                # Cluster B Connector: SSE-Stale-Bail
                # mirror'd vom `_charge_mode_hold_loop`. Vorher schrieb
                # diese Loop blind weiter, auch wenn Crowdergy gar
                # nicht mehr antwortet → User-Manuelle-Änderung an
                # Heizung/WP/AC während 2h SSE-Outage wurde im 30s-
                # Tick wieder überschrieben. Bei plugged WP/SG-Ready
                # potentiell gefährlich.
                staleness = time.time() - self.state.last_sse_event_at
                if staleness > SSE_STALE_THRESHOLD_S:
                    _LOGGER.warning(
                        "entity_control hold: bailing for %s — Crowdergy "
                        "SSE silent for %.1fs (> %ds). User regains "
                        "manual control.",
                        device_id, staleness, SSE_STALE_THRESHOLD_S,
                    )
                    return
                # Raum-Sollwert (#341) ist der kommandierte AN-Wert — je
                # Tick neu lesen, der Solver schreibt ihn zwischen den
                # Ticks fort.
                value = self._effective_control_value(
                    device_id, entity_id, raw_value, on,
                )
                # ECO-Sollwert zuerst: eigene Idempotenz, eigener Breaker,
                # Fremd-Drift im AUTO-Modus pausiert das Gerät genauso wie
                # am Komfort-Sollwert (dann endet der Hold hier).
                if not await self._sync_eco_setpoint(
                    device_id, value, on, hold_mode=hold_mode,
                    verbose=False,
                ):
                    return
                expected = self._expected_state_value(
                    value, on, domain, entity_id,
                )
                actual = self._control_actual_state(entity_id, domain, value)
                if (
                    hold_mode == ENTITY_CONTROL_HOLD_AUTO
                    and expected is not None
                    and self._states_match(actual, expected, domain)
                ):
                    self._note_own_value(entity_id, expected)
                    # AUTO + state stimmt → skip. Spart Service-Calls
                    # und Piep-Bestätigungen bei AC.
                    unheld = 0
                    await asyncio.sleep(HOLD_POLL_INTERVAL)
                    continue
                if (
                    actual is not None
                    and expected is not None
                    and not self._states_match(actual, expected, domain)
                ):
                    # Fremd-Drift im AUTO-Modus =
                    # Nutzer-Eingriff: stammt die Abweichung nicht von
                    # einem EIGENEN Write der letzten
                    # LOCAL_OVERRIDE_GRACE_S, wird der Mensch NICHT
                    # binnen Sekunden überstimmt — Gerät pausieren,
                    # Hold beenden. NUR im AUTO-Modus scharf: ALWAYS
                    # existiert genau für Geräte, deren HA-State die
                    # Realität nicht abbildet (Auto-Reset-Register) —
                    # dort ist eine Abweichung kein Nutzereingriff.
                    if (
                        hold_mode == ENTITY_CONTROL_HOLD_AUTO
                        and self._is_foreign_drift(entity_id, actual, domain)
                    ):
                        self._mark_local_override(
                            device_id, entity_id, actual, expected
                        )
                        return
                    _LOGGER.info(
                        "hold: %s reverted (%r → %r), re-writing",
                        entity_id, expected, actual,
                    )
                elif (
                    expected is not None
                    and self._states_match(actual, expected, domain)
                    and self._is_temperature_setpoint(device_id, entity_id)
                    and time.time()
                    - self.state.last_own_write_at.get(entity_id, 0.0)
                    < ALWAYS_SETPOINT_REFRESH_S
                ):
                    # ALWAYS on a heat-pump setpoint that already shows
                    # the commanded value: refresh at most once per
                    # ALWAYS_SETPOINT_REFRESH_S, not every tick.
                    await asyncio.sleep(HOLD_POLL_INTERVAL)
                    continue
                await self._write_entity_control(
                    entity_id, domain, value, on, verbose=False,
                    device_id=device_id,
                )
                if hold_mode != ENTITY_CONTROL_HOLD_AUTO or expected is None:
                    # ALWAYS re-writes blind by design; without an
                    # expected state nothing can be compared.
                    await asyncio.sleep(HOLD_POLL_INTERVAL)
                    continue
                # AUTO: the entity did not show the commanded value. Each
                # further re-write that changes nothing doubles the wait.
                unheld += 1
                delay = min(
                    HOLD_POLL_INTERVAL * 2 ** min(unheld - 1, 10),
                    HOLD_REWRITE_MAX_BACKOFF,
                )
                if unheld == 3:
                    _LOGGER.warning(
                        "hold: %s does not take over the commanded value "
                        "(%r, shows %r) after %d re-writes — slowing down "
                        "to at most one re-write per %d min",
                        entity_id, expected, actual, unheld,
                        HOLD_REWRITE_MAX_BACKOFF // 60,
                    )
                await asyncio.sleep(delay)
        except asyncio.CancelledError:
            raise
        except Exception:
            _LOGGER.exception("hold loop for %s crashed", device_id)

    @staticmethod
    def _states_match(
        actual: Any, expected: Any, domain: str
    ) -> bool:
        """Ist-State vs. erwarteter Wert — domain-bewusst (CN-6,
        2026-06-11). HA normalisiert number-/input_number-States auf
        Float-Repräsentation ("60.0"), während `value_on`/`value_off`
        meist als "60" konfiguriert sind. Der frühere String-Vergleich
        meldete dadurch nicht existenten Drift und der AUTO-Hold
        schrieb alle 30 s grundlos nach (Muster: `_read_is_on_state`
        vergleicht number-Domains längst numerisch).
        """
        if actual is None or expected is None:
            return False
        # Numerischer Vergleich zuerst — deckt number/input_number UND den
        # WP-Temperatur-Modus auf climate/water_heater ab (Attribut liefert
        # 45.0, konfiguriert ist "45"). Nicht-numerische Werte (HVAC-Modi,
        # Select-Optionen) fallen in den String-Vergleich durch.
        try:
            return float(actual) == float(expected)
        except (TypeError, ValueError):
            pass
        return str(actual) == str(expected)

    def _expected_state_value(
        self,
        raw_value: Any,
        on: bool,
        domain: str,
        entity_id: str | None = None,
    ) -> str | None:
        """Normalise the value we'd compare an entity's current state
        against. Returns a string (HA states are strings), or None when we
        can't decide — in which case the hold-loop re-writes blind (there is
        no passive mode; every hold re-asserts the command).
        """
        if domain in ("switch", "input_boolean", "light", "fan"):
            return "on" if on else "off"
        if raw_value in ("", None):
            return None
        # (#152) Verglichen wird gegen den Wert, den wir WIRKLICH
        # schreiben — der #135-Clamp zieht ihn ggf. an die Grenzen der
        # Entity. Ohne das ist ein konfigurierter Wert ausserhalb des
        # Bereichs eine Dauer-Scheindrift: die Entity haelt korrekt den
        # geklemmten Wert, der Vergleich erwartet den konfigurierten,
        # und der AUTO-Hold deutet die EIGENE Klemmung als
        # Nutzer-Eingriff (#140) und legt das Geraet 2 h still.
        # (Feld colin 2026-08-29: Heizung value 35 gegen Entity-max 30.)
        if entity_id:
            numeric = None
            if domain in ("number", "input_number"):
                try:
                    numeric = float(raw_value)
                except (TypeError, ValueError):
                    numeric = None
            elif is_temperature_control(domain, raw_value):
                numeric = temperature_control_value(raw_value)
            if numeric is not None:
                return str(self._clamp_write_value(
                    entity_id, domain, numeric, warn=False,
                ))
        return str(raw_value)

    def _read_current_state(self, entity_id: str) -> str | None:
        """Read the entity's current state as a string, or None if HA
        has no state or it's unknown / unavailable.
        """
        state = self.hass.states.get(entity_id)
        if state is None:
            return None
        if state.state in ("unknown", "unavailable"):
            return None
        return state.state

    def _control_actual_state(
        self, entity_id: str, domain: str, raw_value: Any
    ) -> str | None:
        """Ist-Wert, gegen den der kommandierte `raw_value` verglichen wird
        (Idempotenz-Guard + Hold-Drift-Repair).

        Temperatur-Modus (WP min/max): `state.state` trägt nur den hvac/
        operation-Modus („heat") — der kommandierte Zustand lebt im
        Ziel-Temperatur-Attribut `temperature` (gleiche Quelle wie der
        Raum-Sollwert-Pfad). Sonst der
        rohe Entity-State wie bisher.
        """
        if is_temperature_control(domain, raw_value):
            state = self.hass.states.get(entity_id)
            if state is None or state.state in ("unknown", "unavailable"):
                return None
            temp = state.attributes.get("temperature")
            return None if temp is None else str(temp)
        return self._read_current_state(entity_id)
