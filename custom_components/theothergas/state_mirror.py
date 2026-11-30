"""DeviceStateMirror — per-Device-Live-State des Coordinators in einem
testbaren Wrapper (Soll-Zustände, Hold-Tasks, Leases, Uhren, Zähler).
"""
from __future__ import annotations

import asyncio
import copy
from dataclasses import dataclass, field
from typing import Any

# Zähler des lokalen PV-Reglers einer Wallbox im Tagesbericht
# `write_counts`: geschriebene Ladestarts und Stromänderungen.
WRITE_COUNT_STARTS = "starts"
WRITE_COUNT_CURRENT_CHANGES = "current_changes"
WRITE_COUNT_REGULATOR_KEYS = (WRITE_COUNT_STARTS, WRITE_COUNT_CURRENT_CHANGES)


@dataclass
class DeviceStateMirror:
    """Single-Source-of-Truth für den Per-Device-Live-State im
    Connector. Authoritative-Quelle bleibt das Backend; der Mirror
    cached die letzten bekannten Werte damit HA-Entities lokal lesen
    können ohne Backend-Roundtrip pro Tick.
    """

    # Crowdergize-State (= Backend devices.is_active gespiegelt). Mit
    # Bootstrap-Flag damit `_async_update_data` vor erstem Refresh-Tick
    # nichts schreibt was vom Backend überschrieben wird.
    active_state: dict[str, bool] = field(default_factory=dict)
    active_state_bootstrapped: bool = False

    # Pro-Device Soll-Zustand (Heating/WW/Aircon-Heat — Boolean ON/OFF).
    on_state: dict[str, bool] = field(default_factory=dict)

    # Pro-Device Cooling-State (Aircon/SG-Ready). Mutex mit on_state
    # wird Solver-side erzwungen, hier bewusst separat damit Dispatch
    # auf getrennte HA-Entities möglich ist.
    cool_state: dict[str, bool] = field(default_factory=dict)

    # Hold-Loop-Tracker — pro Device ein Task der das entity_control
    # gegen User-/HA-Drift hält. Neue Apply ersetzt den alten Task.
    hold_tasks: dict[str, asyncio.Task] = field(default_factory=dict)

    # Hold-Loop-Tracker für Charge-Mode (Battery + Wallbox) — separater
    # Loop weil manche Inverter den Mode autonom resetten.
    charge_mode_hold_tasks: dict[str, asyncio.Task] = field(default_factory=dict)

    # Letzter charge_mode-Wert pro Device, dient als Re-Write-Quelle
    # für den charge_mode_hold_loop.
    held_charge_mode: dict[str, str] = field(default_factory=dict)

    # Aufeinanderfolgende fehlgeschlagene Modus-Writes pro Device. Steuert
    # den Backoff des charge_mode_hold_loop und die Log-Drosselung in
    # `_apply_charge_mode`; der erste gelungene Write löscht den Eintrag.
    charge_mode_fail_streak: dict[str, int] = field(default_factory=dict)

    # Letzter Wallbox-Ladestrom (ganze Ampere) pro Device, den der
    # Solver im „An"/Power-Modus gewählt hat. Wird vom charge_mode_hold_
    # loop zusammen mit dem Modus re-geschrieben (manche Boxen resetten
    # den Strom). Nur gesetzt für Boxen mit gemappter Ladestrom-Entity
    # im Power-Modus; sonst leer (= volle Leistung / kein Strom-Write).
    held_charge_current: dict[str, int] = field(default_factory=dict)

    # Letzte Wallbox-Phasenzahl (1|3) pro Device. Vom
    # Solver im Power-Modus explizit kommandiert (nie „Auto"); der
    # charge_mode_hold_loop schreibt sie zusammen mit Strom + Modus
    # re. Nur gesetzt für Boxen mit gemappter Phasen-Entity.
    held_charge_phases: dict[str, int] = field(default_factory=dict)

    # Lease-Expiry-Tracker (#B2, 2026-08-12) — pro Device ein One-shot-
    # Task, gestartet vom SSE-Stale-Bail des charge_mode_hold_loop:
    # nach COMMAND_LEASE_TTL_S ohne SSE-Event schreibt er EINMAL den
    # per-Typ-Safe-Default (Wallbox → Solar wenn gemappt, Batterie →
    # Passiv), damit ein stickiger Mode-Select nicht die ganze Outage
    # auf dem letzten Cloud-Kommando latcht. Frisches Kommando /
    # AI-off / Removal canceln ihn.
    charge_mode_lease_tasks: dict[str, asyncio.Task] = field(default_factory=dict)

    # Wall-Clock des letzten SSE-Events (any Type). Hold-Loops gaten
    # darauf via SSE_STALE_THRESHOLD_S damit ein Backend-Outage die
    # periodische Re-Write-Logik pausiert.
    last_sse_event_at: float = 0.0

    # Schreib-Circuit-Breaker: je Entity das
    # laufende Stunden-Fenster als (window_start, count). Über
    # WRITE_BREAKER_MAX_PER_HOUR blockt `_write_allowed` jeden
    # weiteren Write bis zur nächsten Stunde.
    entity_write_counts: dict[str, tuple[float, int]] = field(
        default_factory=dict
    )

    # (#136) Geräte, deren Breaker gerade getrippt ist (device_id →
    # Trip-Zeit). Speist das `write_breaker`-Telemetrie-Flag; gecleart,
    # sobald ein Write nach dem Fenster-Rollover wieder durchgeht.
    write_breaker_devices: dict[str, float] = field(default_factory=dict)

    # (#140) Manuelle Übersteuerung: device_id → Wall-Clock, bis zu der
    # die Steuerung dieses Geräts pausiert ist. Speist das
    # `local_override`-Telemetrie-Flag; nach Ablauf übernimmt der
    # Self-Heal-Loop / der nächste MPC-Tick automatisch wieder.
    local_override_until: dict[str, float] = field(default_factory=dict)

    # (#140) Wall-Clock des letzten EIGENEN Service-Calls je Entity —
    # die Referenz, gegen die der AUTO-Hold „Drift von uns" von
    # „Nutzer-Eingriff" trennt (LOCAL_OVERRIDE_GRACE_S).
    last_own_write_at: dict[str, float] = field(default_factory=dict)

    # (#140) Der Wert, den die Entity zuletzt nachweislich von UNS hatte
    # (geschrieben oder bei einem Abgleich schon vorgefunden), je Entity.
    # Fremd-Drift heißt: die Entity zeigt etwas anderes als diesen Wert.
    # Zeigt sie noch unseren alten Wert, während das Kommando schon
    # weiter ist (neuer Raum-Sollwert, ECO-Spiegel), ist das kein Eingriff —
    # der neue Wert ist nur noch nicht geschrieben.
    own_entity_value: dict[str, str] = field(default_factory=dict)

    # (#140) Was die Entity unmittelbar VOR unserem letzten Write zeigte.
    # Steht sie danach unverändert darauf, hat das Gerät den Write nur
    # noch nicht übernommen (Cloud-/Polling-Integrationen melden den
    # neuen Sollwert erst mit dem nächsten Update) — kein Eingriff.
    pre_write_value: dict[str, str] = field(default_factory=dict)

    # (#152) Der Wert, den wir zuletzt WIRKLICH auf die Steuer-Entity
    # eines Geräts geschrieben haben — nach dem #135-Clamp, also das,
    # was am Gerät ankommen konnte, nicht was konfiguriert ist. Quelle
    # für den Wirkungs-Vergleich gegen den gefahrenen Sollwert.
    last_written_value: dict[str, object] = field(default_factory=dict)

    # (#152) Geräte, deren konfigurierter Schaltwert ausserhalb des von
    # der Steuer-Entity akzeptierten Bereichs liegt (device_id →
    # Zeitpunkt der Feststellung). Der Wert kann das Gerät damit nie
    # erreichen; speist das `control_value_rejected`-Telemetrie-Flag
    # und wird gecleart, sobald ein Write ungeklemmt durchgeht.
    value_rejected_devices: dict[str, float] = field(default_factory=dict)

    # (#152) Beginn einer anhaltenden Abweichung zwischen geschriebenem
    # und gefahrenem Sollwert (device_id → Wall-Clock). Erst nach
    # CONTROL_EFFECT_MIN_MISMATCH_S wird daraus ein Befund — ein Gerät
    # darf rampen und verzögert übernehmen.
    effective_mismatch_since: dict[str, float] = field(default_factory=dict)

    # (#341) Raum-Sollwert der modulierenden Heizung: device_id →
    # (True, Steuer-Entity, °C nach Clamp). Ersetzt im AN-Zustand
    # value_on als kommandierten Wert — Hold, Idempotenz, Übersteuerung,
    # ECO-Spiegel und Wirkungs-Kontrolle vergleichen gegen ihn. Gilt nur
    # für den laufenden Heizlauf; ein is_on-Wechsel verwirft ihn.
    room_setpoint_control: dict[str, tuple[bool | None, str, float]] = field(
        default_factory=dict
    )

    # Tagesbudget der Wertwechsel: (device_id, Kanal) → zuletzt
    # geschriebener Wert (überlebt den Tageswechsel — derselbe Wert am
    # nächsten Morgen ist kein Wechsel). Die Anzahl der Wechsel des Tages
    # steht im Schreibzähler unter `<kanal>_changes`.
    budget_last_value: dict[tuple[str, str], str] = field(default_factory=dict)
    # (device_id, Kanal) → Berlin-Datum, an dem der Kanal gesperrt wurde
    # (nur `charge_mode` der Wallbox und `battery_mode`).
    budget_locked: dict[tuple[str, str], str] = field(default_factory=dict)

    # Schreibzähler je Gerät und Berlin-Kalendertag (rein beobachtend,
    # kein Budget, kein Guard): device_id → {"day": ISO-Datum,
    # "channels": {Kanal: Anzahl}, optional "starts" /
    # "current_changes" (lokaler PV-Regler der Wallbox)}. Kanal ist der
    # Rollenname des geschriebenen Slots, nie eine Entity-ID. Kumulativ
    # für den Tag, nur im Arbeitsspeicher — ein Neustart beginnt bei 0.
    write_counts: dict[str, dict[str, Any]] = field(default_factory=dict)

    def _write_count_record(self, device_id: str, day: str) -> dict[str, Any]:
        rec = self.write_counts.get(device_id)
        if rec is None or rec.get("day") != day:
            # Erster Write des Geräts oder Tageswechsel: neuer Tag, bei 0.
            rec = self.write_counts[device_id] = {"day": day, "channels": {}}
        return rec

    def count_write(self, device_id: str, channel: str, day: str) -> None:
        """Einen abgesetzten Service-Call auf `channel` zählen."""
        channels = self._write_count_record(device_id, day)["channels"]
        channels[channel] = channels.get(channel, 0) + 1

    def write_count(self, device_id: str, channel: str, day: str) -> int:
        """Tagesstand eines Kanals (0, wenn heute nichts gezählt ist)."""
        rec = self.write_counts.get(device_id)
        if rec is None or rec.get("day") != day:
            return 0
        return int(rec["channels"].get(channel, 0))

    def count_regulator_action(self, device_id: str, key: str, day: str) -> None:
        """Eine geschriebene Aktion des lokalen PV-Reglers zählen
        (`key` ∈ WRITE_COUNT_REGULATOR_KEYS). Ab der ersten Aktion des
        Tages stehen beide Zähler im Bericht — der andere mit 0."""
        if key not in WRITE_COUNT_REGULATOR_KEYS:
            raise ValueError(f"unknown regulator counter: {key}")
        rec = self._write_count_record(device_id, day)
        for name in WRITE_COUNT_REGULATOR_KEYS:
            rec.setdefault(name, 0)
        rec[key] += 1

    def write_counts_snapshot(self, device_id: str) -> dict[str, Any] | None:
        """Kopie des Tagesstands in der Form des Telemetrie-Felds
        `write_counts`, oder None, wenn für das Gerät nichts gezählt ist."""
        rec = self.write_counts.get(device_id)
        return None if rec is None else copy.deepcopy(rec)
