"""Tagesbudget der Wertwechsel je Gerät und Kanal.

Gegen das Budget zählt nur ein Write mit einem neuen Wert; Wiederholen
desselben Werts steht im Schreibzähler, nicht im Budget. Heizung,
Warmwasser und Klima melden nur — geschrieben wird weiter. Wallbox-
Lademodus und Akku-Modus gehen beim Überschreiten einmal in den
sicheren Zustand und bleiben dort bis Mitternacht.
"""
from __future__ import annotations

import logging
from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

from homeassistant.core import HomeAssistant

from custom_components.theothergas import command_dispatcher as dispatcher_mod
from custom_components.theothergas.const import (
    CONF_CHARGE_MODE_VALUE_LOCK,
    CONF_CHARGE_MODE_VALUE_SOLAR,
    WRITE_BUDGET_CHANGES_PER_DAY,
)
from tests import test_write_counts as wc

_BERLIN = ZoneInfo("Europe/Berlin")
N = WRITE_BUDGET_CHANGES_PER_DAY


def _record(hass: HomeAssistant) -> list[tuple[str, str, dict]]:
    """Alle Service-Calls in Reihenfolge; `select_option` setzt den
    Zustand der Entity, damit Idempotenz-Guards wie im Feld greifen."""
    log: list[tuple[str, str, dict]] = []

    def _handler(domain: str, service: str):
        async def _h(call):
            data = dict(call.data)
            log.append((domain, service, data))
            if service == "select_option":
                hass.states.async_set(data["entity_id"], data["option"])
        return _h

    for domain, service in (
        ("select", "select_option"), ("number", "set_value"),
        ("switch", "turn_on"), ("switch", "turn_off"),
    ):
        hass.services.async_register(domain, service, _handler(domain, service))
    return log


def _changes(coord, device_id: str, channel: str) -> int:
    snap = coord.state.write_counts_snapshot(device_id) or {"channels": {}}
    return snap["channels"].get(channel + "_changes", 0)


def _modes(log) -> list[str]:
    return [d["option"] for dom, svc, d in log if svc == "select_option"]


# ── Zählen ──────────────────────────────────────────────────────────


async def test_repeating_the_same_value_is_no_change(hass: HomeAssistant):
    """„Immer“-Wiederholungen: jeder Write steht im Schreibzähler, aber
    nur der erste zählt als Wechsel."""
    coord = wc.make_coordinator(hass, [wc._wallbox_device()])
    log = _record(hass)
    for _ in range(N + 10):
        assert await coord._apply_charge_mode("w1", "Power", schedule_hold=False)

    assert len(log) == N + 10
    assert wc._channels(coord, "w1") == {"charge_mode": N + 10}
    assert _changes(coord, "w1", "charge_mode") == 1


async def test_same_value_after_midnight_is_no_change(hass: HomeAssistant):
    coord = wc.make_coordinator(hass, [wc._wallbox_device()])
    _record(hass)
    with patch.object(dispatcher_mod, "datetime", wc._FakeDatetime):
        wc._FakeDatetime.current = datetime(2026, 11, 23, 23, 59, tzinfo=_BERLIN)
        await coord._apply_charge_mode("w1", "Power", schedule_hold=False)
        wc._FakeDatetime.current = datetime(2026, 11, 24, 0, 1, tzinfo=_BERLIN)
        await coord._apply_charge_mode("w1", "Power", schedule_hold=False)
        assert _changes(coord, "w1", "charge_mode") == 0
        await coord._apply_charge_mode("w1", "Solar", schedule_hold=False)
        assert _changes(coord, "w1", "charge_mode") == 1


# ── Wärmepumpen: nur melden ─────────────────────────────────────────


async def test_heating_keeps_writing_beyond_the_budget(hass: HomeAssistant, caplog):
    """Heizung über dem Budget: eine WARNING, jeder Write geht weiter
    durch — sie bleibt nie auf AUS stehen."""
    coord = wc.make_coordinator(hass, [wc._switch_device()])
    log = _record(hass)
    hass.states.async_set("switch.kessel", "off")
    total = N + 6
    with caplog.at_level(logging.WARNING, logger=dispatcher_mod.__name__):
        for i in range(total):
            on = i % 2 == 0
            await coord._write_entity_control(
                "switch.kessel", "switch", "", on, verbose=True, device_id="d1",
            )

    assert len(log) == total
    assert log[-1][1] == "turn_off"
    assert _changes(coord, "d1", "control") == total
    assert coord.state.budget_locked == {}
    reached = [r for r in caplog.records if "write budget reached" in r.message]
    assert len(reached) == 1


# ── Wallbox: sicherer Zustand, dann Pause ───────────────────────────


async def _exhaust_wallbox(coord) -> None:
    for i in range(N):
        mode = "Power" if i % 2 == 0 else "Lock"
        assert await coord._apply_charge_mode("w1", mode, schedule_hold=False)


async def test_wallbox_goes_to_solar_once_then_pauses(hass: HomeAssistant):
    dev = wc._wallbox_device()
    dev[CONF_CHARGE_MODE_VALUE_LOCK] = "Lock"
    coord = wc.make_coordinator(hass, [dev])
    log = _record(hass)
    await _exhaust_wallbox(coord)
    assert _changes(coord, "w1", "charge_mode") == N
    before = len(log)

    # Der 25. Wechsel wird durch den sicheren Modus ersetzt.
    assert await coord._apply_charge_mode("w1", "Power") is False
    assert _modes(log)[before:] == ["Solar"]
    assert "w1" not in coord.state.held_charge_mode
    snap = coord.state.write_counts_snapshot("w1")["channels"]
    assert snap["charge_mode_paused"] == 1

    # Danach: kein weiterer Wechsel, auch kein Strom-/Phasen-Write.
    assert await coord._apply_charge_mode(
        "w1", "Power", charge_current_a=10, charge_phases=3,
    ) is False
    assert await coord._apply_charge_mode("w1", "Lock") is False
    assert len(log) == before + 1
    # Die Pause wird einmal gemeldet, nicht je abgewiesenem Befehl.
    snap = coord.state.write_counts_snapshot("w1")["channels"]
    assert snap["charge_mode_paused"] == 1


async def test_write_toward_the_safe_mode_is_never_blocked(hass: HomeAssistant):
    coord = wc.make_coordinator(hass, [wc._wallbox_device()])
    log = _record(hass)
    await _exhaust_wallbox(coord)
    await coord._apply_charge_mode("w1", "Power", schedule_hold=False)  # trip
    before = len(log)

    assert await coord._apply_charge_mode("w1", "Solar", schedule_hold=False)
    assert _modes(log)[before:] == ["Solar"]


async def test_solar_command_at_the_limit_does_not_lock(hass: HomeAssistant):
    """Der Wechsel in den sicheren Modus selbst sperrt nie."""
    coord = wc.make_coordinator(hass, [wc._wallbox_device()])
    _record(hass)
    await _exhaust_wallbox(coord)
    assert await coord._apply_charge_mode("w1", "Solar", schedule_hold=False)
    assert coord.state.budget_locked == {}


async def test_wallbox_without_solar_mode_locks(hass: HomeAssistant):
    dev = wc._wallbox_device()
    dev[CONF_CHARGE_MODE_VALUE_SOLAR] = ""
    dev[CONF_CHARGE_MODE_VALUE_LOCK] = "Lock"
    coord = wc.make_coordinator(hass, [dev])
    log = _record(hass)
    for i in range(N):
        await coord._apply_charge_mode(
            "w1", "Power" if i % 2 == 0 else "Eco", schedule_hold=False,
        )
    before = len(log)
    assert await coord._apply_charge_mode("w1", "Power") is False
    assert _modes(log)[before:] == ["Lock"]


async def test_wallbox_without_any_safe_mode_just_pauses(hass: HomeAssistant):
    dev = wc._wallbox_device()
    dev[CONF_CHARGE_MODE_VALUE_SOLAR] = ""
    coord = wc.make_coordinator(hass, [dev])
    log = _record(hass)
    await _exhaust_wallbox(coord)
    before = len(log)
    assert await coord._apply_charge_mode("w1", "Power") is False
    assert len(log) == before


async def test_wallbox_is_free_again_after_midnight(hass: HomeAssistant):
    coord = wc.make_coordinator(hass, [wc._wallbox_device()])
    log = _record(hass)
    with patch.object(dispatcher_mod, "datetime", wc._FakeDatetime):
        wc._FakeDatetime.current = datetime(2026, 11, 23, 12, 0, tzinfo=_BERLIN)
        await _exhaust_wallbox(coord)
        assert await coord._apply_charge_mode("w1", "Power") is False
        wc._FakeDatetime.current = datetime(2026, 11, 24, 0, 1, tzinfo=_BERLIN)
        before = len(log)
        assert await coord._apply_charge_mode("w1", "Power", schedule_hold=False)
        assert _modes(log)[before:] == ["Power"]
        assert coord.state.budget_locked == {}


# ── Akku: passiv, dann Pause ────────────────────────────────────────


async def test_battery_goes_passive_once_then_pauses(hass: HomeAssistant):
    coord = wc.make_coordinator(hass, [wc._battery_device()])
    log = _record(hass)
    hass.states.async_set("select.bat_mode", "Passiv")
    hass.states.async_set("number.bat_setpoint", "0", {"min": -3000, "max": 3000})
    for i in range(N):
        if i % 2 == 0:
            assert await coord._apply_battery_setpoint("b1", "charge", 1.0)
        else:
            assert await coord._apply_battery_setpoint("b1", "passive", 0.0)
    assert _changes(coord, "b1", "battery_mode") == N
    assert hass.states.get("select.bat_mode").state == "Passiv"
    before = len(log)

    # Der 25. Wechsel (nach Aktiv) wird abgewiesen; der Akku steht schon
    # passiv, also kein zusätzlicher Write — auch kein Sollwert.
    assert await coord._apply_battery_setpoint("b1", "charge", 2.0) is False
    assert await coord._apply_battery_setpoint("b1", "discharge", -1.0) is False
    assert len(log) == before
    # Passiv bleibt jederzeit erlaubt.
    assert await coord._apply_battery_setpoint("b1", "passive", 0.0) is True


async def test_battery_active_at_the_limit_is_set_passive(hass: HomeAssistant):
    """Steht der Akku beim Überschreiten aktiv, schreibt der Connector
    einmal Passiv."""
    coord = wc.make_coordinator(hass, [wc._battery_device()])
    log = _record(hass)
    hass.states.async_set("select.bat_mode", "Passiv")
    hass.states.async_set("number.bat_setpoint", "0", {"min": -3000, "max": 3000})
    for i in range(N + 1):
        if i % 2 == 0:
            await coord._apply_battery_setpoint("b1", "charge", 1.0)
        else:
            await coord._apply_battery_setpoint("b1", "passive", 0.0)
    # 25 Wechsel: der 25. (nach Aktiv) wurde durch Passiv ersetzt.
    assert hass.states.get("select.bat_mode").state == "Passiv"
    assert _modes(log).count("Aktiv") == N // 2
    assert coord.state.budget_locked != {}


async def test_battery_setpoint_changes_do_not_count(hass: HomeAssistant):
    """Der Akku-Sollwert ist vom Budget ausgenommen."""
    coord = wc.make_coordinator(hass, [wc._battery_device()])
    log = _record(hass)
    hass.states.async_set("select.bat_mode", "Passiv")
    hass.states.async_set("number.bat_setpoint", "0", {"min": -3000, "max": 3000})
    for i in range(N * 3):
        assert await coord._apply_battery_setpoint("b1", "charge", 0.5 + i * 0.1)
    assert sum(1 for _d, svc, _x in log if svc == "set_value") == N * 3
    assert _changes(coord, "b1", "battery_mode") == 1
    assert coord.state.budget_locked == {}


async def test_a_broken_change_counter_never_costs_a_write(hass: HomeAssistant):
    coord = wc.make_coordinator(hass, [wc._wallbox_device()])
    log = _record(hass)

    def _boom(*_a, **_k):
        raise RuntimeError("counter broken")

    coord.state.count_write = _boom
    assert await coord._apply_charge_mode("w1", "Power", schedule_hold=False)
    assert _modes(log) == ["Power"]


async def test_hand_command_with_ai_off_is_never_paused(hass: HomeAssistant):
    """AI aus: es kommen nur Hand-Befehle an — die sperrt das Budget nie."""
    coord = wc.make_coordinator(hass, [wc._wallbox_device()])
    log = _record(hass)
    await _exhaust_wallbox(coord)
    assert await coord._apply_charge_mode("w1", "Power") is False  # gesperrt
    coord.state.active_state["w1"] = False
    before = len(log)
    assert await coord._apply_charge_mode("w1", "Power") is True
    assert _modes(log)[before:] == ["Power"]
