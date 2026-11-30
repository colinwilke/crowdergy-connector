"""Constants for the Crowdergy Connector integration."""

import json
from pathlib import Path

# Pull the version from manifest.json so we have a single source of
# truth. Used in HTTP User-Agent strings (Nominatim's TOS asks for a
# descriptive UA; bumping it along with each release keeps drift out).
_MANIFEST = json.loads((Path(__file__).parent / "manifest.json").read_text())
VERSION: str = _MANIFEST["version"]
USER_AGENT: str = (
    f"crowdergy-connector/{VERSION} "
    "(+https://github.com/colinwilke/crowdergy-connector)"
)

DOMAIN = "theothergas"
DEFAULT_API_URL = "https://api.theothergas.de"
CONF_API_URL = "api_url"
CONF_EMAIL = "email"
# Onboarding-Symmetrie #39: der HACS-Connector pairt jetzt
# per Code (POST /connector/claim) statt Email/Passwort — wie die Box.
# CONF_EMAIL bleibt für Bestands-Entries + Box-Import erhalten.
CONF_PAIRING_CODE = "pairing_code"
CONF_ACCESS_TOKEN = "access_token"
CONF_REFRESH_TOKEN = "refresh_token"
CONF_USER_ID = "user_id"
CONF_DEVICES = "devices"
CONF_DEVICE_ID = "device_id"
# Heating + Warmwater haben jeweils ein eigenes thermisches Modell im
# joint MPC. Ein warmwater-Gerät kann via CONF_SHARES_HARDWARE_WITH
# erklären, dass es einen Verdichter mit einem heating-Gerät teilt
# (joint-power-constraint serverseitig).
DEVICE_TYPES = [
    "solar", "battery", "wallbox", "grid",
    "heating", "warmwater", "aircon",
    "generic", "haushalt",
]

# Device types the Crowdergy app can switch on/off through the
# user-mapped entity_control. Solar / Grid / Haushalt sind read-only.
# SSOT hier in const.py — vorher dupliziert in
# config_flow.py (`_CONTROLLABLE_TYPES`) und switch.py
# (`_CROWDERGIZE_TYPES`, dort fehlte `aircon` → Klimaanlagen bekamen
# nie einen Crowdergy-AI-Switch).
CONTROLLABLE_TYPES = frozenset(
    {"battery", "wallbox", "heating", "warmwater", "aircon", "generic"}
)


CONF_DEVICE_NAME = "device_name"
CONF_DEVICE_TYPE = "device_type"

# v3.0 Konfigurations-Modus pro Gerät. User wählt einmal im Anlage-
# Flow wie er sein Gerät konfiguriert; folgende Steps wechseln daraufhin
# ihr Schema (Manuell = alle Entities einzeln; Climate = climate.*-
# Entity + abgeleitete Steuerung + Modi). Aktuell relevant nur für
# heating + warmwater. Wallbox + sonstige laufen immer "manual" (Wert
# implizit, Step wird übersprungen). Edit-Flow zeigt den Picker nicht;
# wer den Modus wechseln will: Gerät entfernen + neu anlegen.
CONF_DEVICE_CONFIG_MODE = "config_mode"
CONFIG_MODE_MANUAL = "manual"
CONFIG_MODE_CLIMATE = "climate"

# v3.0 Zweite Power-Entity für bidirektionale Geräte (Grid-
# Einspeisung, Batterie-Ladung, später V2G-Wallbox). Wenn nur das
# erste Power-Feld gesetzt ist, gilt der signed-Convention-Path
# (positiv = aus dem Device, negativ = ins Device) plus der bekannte
# invert_power_sign-Toggle. Wenn beide gesetzt sind, computet der
# Coordinator power = power_1 − power_2 analog zur Energie-Logik.
CONF_ENTITY_POWER_2 = "entity_current_power_kw_2"
CONF_DISTRICT = "district"
CONF_CITY = "city"
CONF_REGION = "region"
# The 16 German states, official German spelling — the closed option set
# the region (Bundesland) dropdown offers so the Crowdwerk map doesn't
# split "NRW" vs "Nordrhein-Westfalen" into separate groups. SSOT mirrors
# the backend's app/location_normalize.GERMAN_STATES. Single-region V1:
# every user is in Germany. Stadt/Stadtteil stay free text (open sets).
GERMAN_STATES: tuple[str, ...] = (
    "Baden-Württemberg",
    "Bayern",
    "Berlin",
    "Brandenburg",
    "Bremen",
    "Hamburg",
    "Hessen",
    "Mecklenburg-Vorpommern",
    "Niedersachsen",
    "Nordrhein-Westfalen",
    "Rheinland-Pfalz",
    "Saarland",
    "Sachsen",
    "Sachsen-Anhalt",
    "Schleswig-Holstein",
    "Thüringen",
)
# Integration-wide (not per-device): an HA sensor with the current
# outdoor temperature in °C. Optional — when missing, the backend
# falls back to Open-Meteo for the user's location every 15 min.
CONF_ENTITY_OUTDOOR_TEMP = "entity_outdoor_temp_c"
CONF_ENTITY_POWER = "entity_current_power_kw"
# Wenn True: power_kw vor dem PATCH ans Backend mit -1 multiplizieren.
# Crowdergy-Konvention: positiv = Bezug / Verbrauch / Lade, negativ =
# Einspeisung / Abgabe / Entlade. Manche Wechselrichter exposen ihre
# Wirkleistung umgekehrt (positiv beim Einspeisen). Dieser Toggle
# erspart dem User ein HA-Template — er muss nur die existierende
# Sensor-Entity wählen + diesen Haken setzen.
CONF_INVERT_POWER_SIGN = "invert_power_sign"
CONF_ENTITY_SOC = "entity_soc_percent"
# Wallbox-only read-only field.
CONF_ENTITY_VEHICLE_STATUS = "entity_vehicle_status"
# Heatpump (and hot-water tank) read-only current-temperature entity.
# Optional — devices without a temp sensor leave it null. The setpoint
# entity was removed in v2.5.3: Crowdergy never wrote it, and the
# stored value duplicated information the user controls via their own
# HA heating integration.
CONF_ENTITY_CURRENT_TEMP = "entity_current_temp_c"
# Optional per-device kWh meter. Must be an HA sensor with
# `state_class: total_increasing` (lifetime cumulative). The
# Crowdergy backend stores the raw value and derives day / month /
# year totals via SQL `date_trunc` deltas — never integrate this
# from `power_kw` (5–10 % drift compounds badly). Devices without
# such a sensor mapped just keep the kW-only display in the app.
CONF_ENTITY_ENERGY_TOTAL = "entity_energy_total"
# Optional second `total_increasing` kWh counter for the OTHER
# direction. Offered for bidirectional device types (battery, grid,
# later V2G wallbox) where HA typically exposes the two flows as
# separate cumulative sensors. Semantically: `entity_energy_total`
# above carries the "consumed by device" counter (battery charge,
# grid import); this field carries the "delivered by device" counter
# (battery discharge, grid export). When both are mapped the
# coordinator computes a signed net Δ so the backend stores a
# single value per row.
# Config key stays `entity_energy_discharged_total` for stored-config
# backward compatibility — pre-v1.24 it was battery-only.
CONF_ENTITY_ENERGY_DISCHARGED_TOTAL = "entity_energy_discharged_total"

# As of v1.8.0 Crowdergy controls each device via a single user-mapped
# entity. When the Crowdergy app flips the device on/off (or, later, the
# smart controller does), the connector writes `value_on` / `value_off`
# to `entity_control`. Replaces the previous typ-specific writable
# entity mappings (entity_is_active / entity_soc_min / entity_soc_max /
# entity_charge_mode) which are no longer used.
CONF_ENTITY_CONTROL = "entity_control"
CONF_VALUE_ON = "value_on"
CONF_VALUE_OFF = "value_off"

# ── Temperatur-Modus für Wärmepumpen (heating / warmwater, 2026-07-02) ──
# User-Vorgabe: WPs werden NIE hart an/aus geschaltet — stattdessen
# interpretiert der Connector die gemappten value_on / value_off als
# ZIEL-TEMPERATUREN (AN = Maximal-/Komforttemperatur, AUS = Minimal-/
# Eco-Temperatur) und schreibt sie via `set_temperature`. Die WP regelt
# Laufzeit/Takten dann selbst; ein hartes `set_hvac_mode("off")` /
# `set_operation_mode("off")` gibt es in diesem Modus nicht mehr.
# Aktiv, wenn die Steuer-Entity climate.* / water_heater.* ist UND der
# gemappte Wert numerisch parst. number/input_number-Steuer-Entities
# schreiben ohnehin schon Temperatur-Setpoints (`set_value`) — das ist
# das etablierte Warmwasser-Muster, das hier auf climate/water_heater
# verallgemeinert wird. Nicht-numerische Werte (Legacy-HVAC-Modi wie
# "heat"/"off") laufen weiter über den alten Modus-Schreibpfad.
TEMPERATURE_CONTROL_DOMAINS = ("climate", "water_heater")
# Typen, für die der Config-Flow im Values-Step Temperatur-Felder statt
# HVAC-Modus-Dropdowns anbietet (aircon bleibt bewusst Modus-basiert:
# Kühlen hat invertierte Temperatur-Semantik).
TEMPERATURE_CONTROL_TYPES = ("heating", "warmwater")


def temperature_control_value(raw) -> float | None:
    """Parse a mapped value_on / value_off as a °C target temperature.

    Returns None for empty / non-numeric values (= legacy mode-string
    mapping such as "heat"/"off").
    """
    if raw in ("", None) or isinstance(raw, bool):
        return None
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def is_temperature_control(domain: str, raw_value) -> bool:
    """True when a write against this control entity is a temperature
    setpoint (WP min/max mode) rather than a mode switch."""
    return (
        domain in TEMPERATURE_CONTROL_DOMAINS
        and temperature_control_value(raw_value) is not None
    )

# Climate-first Onboarding für heating + warmwater (v2.6.0+). Wenn der
# User eine climate.* Entity wählt, leitet der Connector daraus
# automatisch ab: Steuerung (set_hvac_mode), Ist-Temperatur (Attribut
# current_temperature), Heiz/Kühl-Modi (hvac_modes). Form-only Feld —
# beim Speichern kopieren wir den Wert auf entity_control +
# entity_current_temp_c, sodass die Coordinator/Backend-Pipeline
# unverändert bleibt. Leer = klassischer Pfad mit separater Steuer-
# und Ist-Temperatur-Entity.
CONF_ENTITY_CLIMATE = "entity_climate"

# v3.0.6 Warmwasser-Variante zu CONF_ENTITY_CLIMATE: viele
# Brauchwasser-WPs erscheinen in HA als water_heater.* statt
# climate.* — separates Form-Feld mit eigenem Domain-Selector
# damit der EntitySelector nur passende Optionen anbietet.
# _apply_climate_first collapsed beides aufs gleiche entity_control
# zum Speichern.
CONF_ENTITY_WATER_HEATER = "entity_water_heater"

# Wallbox-only: separate write-target for the Lademodus picker in the iOS
# app. Settable HA select entity (typically with "Lock Mode" / "Power Mode" /
# "Solar Pure Mode" — or any other options the user has configured on their
# wallbox integration). Distinct from entity_control because the user
# wants three-way manual control rather than a binary on/off mapping.
CONF_ENTITY_CHARGE_MODE = "entity_charge_mode"

# Wallbox-only ternary mapping for the charge-mode select entity (v2.2+).
# The Crowdergy app exposes three explicit modes — "Aus", "An",
# "Solaroptimiert" — plus the AI auto-pilot. Each maps onto one of the
# wallbox's HA select-options (e.g. "Lock Mode" / "Power Mode" /
# "Solar Pure Mode" on a go-eCharger; "Off" / "Boost" / "Eco" on
# others). v2.1 and earlier had the user enter these strings in the
# iOS app — moving the mapping here keeps all infrastructure plumbing
# in one place alongside CONF_VALUE_ON / OFF and CONF_VEHICLE_STATUS_*.
# Internal token names track the solver's vocabulary:
#   * lock  → "Aus"             (charging blocked)
#   * power → "An"              (max-power push)
#   * solar → "Solaroptimiert"  (PV-surplus follow)
# Any mode the user leaves blank simply doesn't get a button in iOS.
CONF_CHARGE_MODE_VALUE_LOCK = "charge_mode_value_lock"
CONF_CHARGE_MODE_VALUE_POWER = "charge_mode_value_power"
CONF_CHARGE_MODE_VALUE_SOLAR = "charge_mode_value_solar"

# Wallbox-only OPTIONAL Ladestrom-Steuerung. Analog zum
# Batterie-Power-Setpoint: eine HA-Number-Entity die den Ladestrom in
# Ampere setzt (typisch 6–16 A). Wenn der User sie mappt, nimmt das
# Backend an, dass die Box im „An"/Power-Modus mit variablem Strom
# laden kann — der Solver wählt dann den optimalen Strom und der
# Connector schreibt ihn (ganze Ampere) BEVOR er den Power-Modus an
# der entity_charge_mode setzt. Bleibt das Feld leer, ist „An" = volle
# Leistung (Verhalten unverändert). Solar/Lock tragen nie einen Strom.
CONF_ENTITY_WALLBOX_CHARGE_CURRENT = "entity_wallbox_charge_current_a"

# Wallbox-only OPTIONALE 1/3-Phasen-Umschaltung (2026-07-19; go-e
# Phasen-Select „nur 1"/„nur 3"/„Auto"). Eine Select-Entity, die die
# Phasenzahl stellt, plus die zwei Options-Strings für 1- bzw.
# 3-phasig. Sind Entity UND beide Werte gemappt (und die Ladestrom-
# Entity dazu), meldet der Connector `wallbox_supports_phase_switching`
# ans Backend — der Solver darf dann bis zum 1-Phasen-6-A-Floor
# (~1,4 kW) dimmen statt nur bis ~4,1 kW (3-phasig) und kommandiert
# die Phase EXPLIZIT je Tick (`phases: 1|3` im set_charge_mode-
# Command). Der „Auto"-Wert der Box wird bewusst NIE geschrieben: ein
# extern gerechnetes Ampere-Kommando ist unter Auto ×3-mehrdeutig
# (1- vs 3-phasig). Schreib-Reihenfolge: Phase VOR Strom VOR Modus.
CONF_ENTITY_WALLBOX_PHASE_MODE = "entity_wallbox_phase_mode"
CONF_VALUE_WALLBOX_PHASE_1 = "value_wallbox_phase_1"
CONF_VALUE_WALLBOX_PHASE_3 = "value_wallbox_phase_3"

# Battery dispatch v3.8.0 (Phase 3 Option D, 2026-06-02). Aus den alten
# 4 mode-string Werten wird ein 2-Entity-Setup mit kontinuierlichem
# Power-Setpoint. Backend Solver wählt:
#   * Mode aktiv vs passiv      → entity_battery_mode (Select)
#   * signed Power-Setpoint kW  → entity_battery_power_setpoint (Number)
# HA-Automation hält den Wert bei aktiv, schreibt nichts bei passiv
# (= WR-Native-PV-Priority).
CONF_ENTITY_BATTERY_MODE = "entity_battery_mode"
CONF_VALUE_BATTERY_MODE_ACTIVE = "value_battery_mode_active"
CONF_VALUE_BATTERY_MODE_PASSIVE = "value_battery_mode_passive"
CONF_ENTITY_BATTERY_POWER_SETPOINT = "entity_battery_power_setpoint_w"
# Sign-Convention: solver-intern + = laden, − = entladen. Wenn der
# Inverter umgekehrt verdrahtet ist (z.B. − = laden), kann der User
# hier invertieren — Connector multipliziert dann mit −1 vor dem Write.
CONF_BATTERY_SETPOINT_INVERT_SIGN = "battery_setpoint_invert_sign"

# Wallbox-only ternary mapping for the vehicle-status sensor (v2.0+).
# Pre-v2.0 the connector forwarded the raw HA state string and the
# backend / iOS tried to interpret it from localized labels — fragile.
# Now the user maps each of their wallbox's possible states to one of
# three normalised values:
#   * 'plugged'    — a car is connected (charging / connected / paused / …)
#   * 'unplugged'  — no car (idle / disconnected / …)
#   * 'error'      — fault / authorisation error / cable error
# Coordinator normalises before pushing; mapping stays local to HA.
# If none of the three values is configured the connector falls back
# to passing the raw string (back-compat with pre-v2.0 config entries).
CONF_VEHICLE_STATUS_VALUE_PLUGGED = "vehicle_status_value_plugged"
CONF_VEHICLE_STATUS_VALUE_UNPLUGGED = "vehicle_status_value_unplugged"
CONF_VEHICLE_STATUS_VALUE_ERROR = "vehicle_status_value_error"

# Warmwater-only: the backend device id of the heating device that
# shares the same compressor as this warmwater device. Sent to the
# backend on POST /devices so the joint solver can enforce
# `P_heat + P_ww ≤ P_compressor_max`. Optional — leave empty for a
# standalone WW heater on a separate appliance.
CONF_SHARES_HARDWARE_WITH = "shares_hardware_with_device_id"

# Hold-mode for entity_control: how the connector handles devices whose
# Modbus registers / OCPP transaction state revert to a default after a
# few seconds (Kostal, SMA, some OCPP wallboxes …).
# "always" (default) — write once, then re-write every 30 s for as long
#                      as Crowdergize is active. Harmless on devices
#                      that hold fine; rescues those that don't.
# "never"            — write once, leave it alone. For low-traffic
#                      Modbus setups; assumes the device sticks.
CONF_ENTITY_CONTROL_HOLD = "entity_control_hold"
# Drei Modi für die Steuer-Entitäts-Hold-Loop (gilt für entity_control
# bei heating/warmwater/generic und für entity_charge_mode bei wallbox/
# battery):
#   "auto"   — Default für neue Geräte. Aktuell identisch zu "always"
#              (alle 30 s nachschreiben). Reserviert für zukünftige
#              Smart-Verifikation: erstmal nachschreiben, dann nach
#              stabilen Reads aufhören.
#   "always" — User-explizit: immer nachschreiben, kein Smart.
#   "never"  — Einmal schreiben, dann Crowdergy fasst die Entity nicht
#              mehr an (für Geräte die bei jedem Schreiben piepen,
#              eine Aktion auslösen oder ein Display einschalten).
ENTITY_CONTROL_HOLD_AUTO = "auto"
ENTITY_CONTROL_HOLD_ALWAYS = "always"
ENTITY_CONTROL_HOLD_NEVER = "never"

# v3.26: CONF_INCLUDED_IN_HAUSHALT entfernt — der Haushalt-Doppelzähl-
# Fix ist durch den generischen parent_device_id-Baum im Backend
# ersetzt (konfiguriert in der Crowdergy-App, „Übergeordnetes Gerät").
# In Bestands-Config-Entries gespeicherte Werte bleiben schlafend
# liegen und werden ignoriert.

# Cooling-Capability für heating-family. Capability-Flag + entity /
# value mappings für die Kühl-Seite. supports_cooling=True →
# Solver-Layout schaltet auf Dual-Mode MILP; Connector dispatcht die
# Kühl-Entscheidung an entity_cool_control ODER ruft bei nativen
# climate.* Entities `set_hvac_mode('cool')` gegen entity_control auf.
CONF_SUPPORTS_COOLING = "supports_cooling"
CONF_ENTITY_COOL_CONTROL = "entity_cool_control"
CONF_VALUE_COOL_ON = "value_cool_on"
CONF_VALUE_COOL_OFF = "value_cool_off"

# Solver-only Telemetry-Felder (v3.3+, Phase-0-Infra). Pro Gerätetyp
# eine Liste optionaler HA-Sensor-Entities, deren Wert pro Tick als
# `extra: {key: value, ...}` mit dem Telemetry-PATCH mitläuft.
# Backend (app/mpc/solver_fields.py) ist Single Source of Truth für
# Validierung — Connector schiebt locker rüber, Backend filtert
# unbekannte/falsche Werte raus.
# Neue Solver-Eingabe = (1) Eintrag hier + (2) Registry-Eintrag im
# Backend + (3) Worker liest via `read_extra(latest_tele.extra, key)`.
# UI bleibt unangetastet — diese Felder sind explizit nicht für die
# iOS-App gedacht.
CONF_ENTITY_VORLAUF_TEMP = "entity_vorlauf_temp_c"


# ── Wirkungs-Kontrolle ────────────────────────────
# Optionaler Read-Slot für ALLE steuerbaren Typen: die Entity, an der
# abzulesen ist, welchen Sollwert das GERÄT tatsächlich fährt — im
# Unterschied zu dem Wert, den wir in die Steuer-Entity geschrieben
# haben. Die beiden sind nicht dasselbe: eine Stiebel-WP im
# Programmbetrieb hält je nach Zeitfenster den Komfort- ODER den
# ECO-Sollwert und ignoriert den jeweils anderen; Crowdergy schreibt
# aber nur den einen. Der geschriebene Wert steht dann brav in seiner
# Entity, das Gerät fährt einen anderen — und ohne diesen Slot merkt
# das niemand (Feld colin 2026-08-29: Komfort-WW 35 geschrieben, WP
# fuhr durchgehend ECO 49,5).
# Beispiele Stiebel ISG: sensor.<wp>_target_temperature_water (WW),
# sensor.<wp>_target_temperature_hk_1 (Heizkreis). Leer = kein
# Vergleich, kein Zustand — das ist der Normalfall bei Geräten, die
# ihren gefahrenen Sollwert nicht exponieren.
CONF_ENTITY_EFFECTIVE_SETPOINT = "entity_effective_setpoint"

# ── ECO-Sollwert mitschreiben (heating/warmwater) ────────────────────
# Optionaler zweiter STEUER-Slot neben `entity_control`. Manche WPs
# (Stiebel ISG im Programmbetrieb) halten je nach Zeitfenster den
# Komfort- ODER den ECO-Sollwert und ignorieren den anderen — ein
# Befehl nur auf den Komfort-Sollwert bleibt dann wirkungslos. Ist hier
# eine schreibbare Entity gemappt, schreibt der Connector JEDE
# Ziel-Temperatur, die er nach `entity_control` schreibt (AN = value_on,
# AUS = value_off), zusätzlich hierher — mit eigenem Clamp, eigener
# Idempotenz und eigenem Circuit-Breaker. Nur numerische Werte werden
# gespiegelt (Temperatur-Modus); Modus-Strings/Schalter nie.
# Connector-lokal (kein Backend-Feld). Leer = Verhalten wie bisher.
CONF_ENTITY_CONTROL_ECO = "entity_control_eco"
# Gerätetypen, für die der Slot angeboten und geschrieben wird.
ECO_SETPOINT_TYPES = frozenset({"heating", "warmwater"})

# Toleranz des Vergleichs (K bzw. Einheit der Entity). Deckt Rundung
# (0,5-K-Raster) und Anzeige-Quantisierung ab, ohne einen echten
# Registerwechsel zu verschlucken.
CONTROL_EFFECT_TOLERANCE = 0.6
# Erst nach dieser Zeit gilt eine Abweichung als Befund. Ein Gerät darf
# rampen, nachlaufen und seinen Wert verzögert übernehmen — gemeldet
# wird nur, was sich NICHT von selbst auflöst.
CONTROL_EFFECT_MIN_MISMATCH_S = 900.0

# ── Hausverbrauchs-Flow-Sensoren (CN-#42, 2026-06-15) ─────────────────
# „House Consumption decomposed by source" — drei optionale Live-Power-
# Sensoren (W ≥0), die der Vendor (Kostal/Fronius/SMA-Hybrid) direkt
# misst: wie viel des aktuellen HAUSVERBRAUCHS aus PV, Batterie bzw.
# Netz gedeckt wird. Sitzen je beim semantisch passenden Gerät:
#   * HC-from-PV      → Solar-Device
#   * HC-from-Battery → Battery-Device
#   * HC-from-Grid    → Grid-Device
# Plus EIN optionaler 4. Sensor (PV→Batterie-Ladeleistung, W ≥0) am
# Battery-Device, falls der Inverter ihn direkt liefert.
# Diese Werte verlassen die Box NICHT als typed Columns, sondern laufen
# über die `telemetry.extra`-Pipeline (wie `vorlauf_temp_c`) als kW mit.
# Backend (#41, `GET /users/me/energy/today`) bucketet sie pro Slot und
# leitet daraus den Hausverbrauchs-Stack-Chart ab (PV→Haus / Bat→Haus /
# Netz→Haus + Lade-Split + Einspeisung). NICHT vom Solver gelesen —
# reine Chart-Eingabe. Default-DENY-Allowlist unten erlaubt nur `sensor`.
CONF_ENTITY_HC_PV_POWER = "entity_home_consumption_pv_power"
CONF_ENTITY_HC_BATTERY_POWER = "entity_home_consumption_battery_power"
CONF_ENTITY_HC_GRID_POWER = "entity_home_consumption_grid_power"
CONF_ENTITY_PV_TO_BATTERY_POWER = "entity_pv_to_battery_power"

# Hold loop timing. Initial 10 s lets the apply call's effect
# propagate before the first rewrite. 30 s catches most auto-revert
# cycles (Kostal's is 60 s).
HOLD_INITIAL_DELAY = 10
HOLD_POLL_INTERVAL = 30
# AUTO hold: a re-write that the entity does not take over (it still
# shows another value at the next tick) doubles the wait before the next
# one, up to this cap — a value the device refuses is not hammered in
# every 30 s. The first tick on which the entity shows the commanded
# value restores the 30 s cadence; a new command starts a fresh hold.
HOLD_REWRITE_MAX_BACKOFF = 3600
# ALWAYS hold on a temperature setpoint of a heating / hot-water device:
# the blind refresh of a value the entity already shows happens at most
# once per this interval. These registers sit in the heat pump's
# controller; a refresh every 30 s is ~2900 writes a day. A visible
# deviation and a new command are still written at once.
ALWAYS_SETPOINT_REFRESH_S = 3600

# v2.4: separate, tighter hold cadence for the charge-mode entity
# (input_select for battery Lademodus + wallbox Lademodus). User-
# reported: some inverters reset the mode after ~15 s if not
# refreshed, so the 30 s entity_control cadence is too slow for
# this path. Initial delay matches HOLD_INITIAL_DELAY so the
# debounce-after-write rhythm stays consistent.
CHARGE_MODE_HOLD_INITIAL_DELAY = 10
CHARGE_MODE_HOLD_INTERVAL = 15
# Schlägt der Modus-Write fehl (Ziel-Gerät antwortet nicht), verdoppelt
# der Hold seinen Abstand je Fehlschlag bis zu diesem Deckel, statt im
# 15-s-Takt gegen ein totes Gerät zu schreiben. Der erste gelungene
# Write setzt die Kadenz zurück.
CHARGE_MODE_HOLD_MAX_BACKOFF = 300

# v2.4.2: safety guard. If no SSE event (ping or data) has arrived in
# this many seconds, the hold-loop assumes Crowdergy is offline or
# unreachable and bails — the inverter's native logic regains control
# rather than being stuck on the last commanded mode. Backend sends
# `{"type":"ping"}` every 15 s, so 60 s = 4 missed pings = honest
# "Crowdergy is gone" signal without false-triggering on a single
# packet loss.
SSE_STALE_THRESHOLD_S = 60

# #B2 Kommandos als Lease: der SSE-Stale-Bail oben stoppt
# nur das RE-WRITE — auf einer Box mit stickigem Mode-Select (go-e)
# bleibt der zuletzt geschriebene Modus trotzdem stehen (ein latchendes
# power/lock, solange die Cloud tot ist: die Restlücke der Worker-Stall-
# Incidents 2026-07-19/20, „ganzer Prozess tot ⇒ nur ein Connector-
# seitiges Command-TTL hilft"). Nach COMMAND_LEASE_TTL_S ohne SSE-Event
# schreibt der Connector deshalb EINMAL den per-Typ-Safe-Default:
# Wallbox → Solar-Modus wenn gemappt (NIE lock/power ohne lebende
# Cloud), Batterie → Passiv. Kommt SSE vorher zurück, passiert nichts —
# der nächste MPC-Tick re-etabliert den Zustand ohnehin. 15 min ≫ jedem
# normalen Reconnect-Blip, ≪ einer Nacht am falschen Modus.
COMMAND_LEASE_TTL_S = 900

# Schreib-Circuit-Breaker: harter Zähler je
# (Entity, Stunde). Über der Schwelle stoppt der Connector JEDEN
# weiteren Write auf diese Entity bis zur nächsten Stunde und meldet
# den Zustand ans Backend (`write_breaker`-Telemetrie-Flag →
# /me/health). Ein Guard, dessen Korrektheit die einzige Verteidigung
# ist (Idempotenz-Vergleich, Hold-Modus), ist keine Verteidigung —
# der Breaker fängt JEDE künftige Write-Storm-Regression, egal wo der
# Bug sitzt. Schwelle bewusst DEUTLICH über der legitimen Obergrenze:
# der ALWAYS-Hold schreibt blind alle 15 s (Charge-Mode) bzw. 30 s
# (entity_control) = max ~240 Writes/h je Entity; 500 lässt Retries/
# Selbst-Heilung Luft und trippt trotzdem auf jeden echten Storm
# (der 2026-06-Piep-Storm lag bei >1000/h).
WRITE_BREAKER_MAX_PER_HOUR = 500

# Tagesbudget für Wertwechsel je Gerät und Kanal (Berlin-Tag). Gegen
# das Budget zählt nur ein Write mit einem NEUEN Wert — das Wiederholen
# desselben Werts (Hold, „immer“) steht im Schreibzähler, aber nicht im
# Budget. Hintergrund: Sollwert-Register sitzen in der Gerätesteuerung
# (Stiebel ISG u. a.); Angaben zur Zyklenfestigkeit reichen bis hinunter
# auf ~10.000.
#   * Heizung / Warmwasser / Klima (`control`, `cool_control`, `eco`):
#     das Budget meldet nur (WARNING + Zähler `<kanal>_changes`),
#     geschrieben wird weiter — eine Wärmepumpe hat keinen sicheren
#     Zustand, in dem sie bis Mitternacht stehen bleiben dürfte.
#   * Wallbox-Lademodus und Akku-Modus (`charge_mode`, `battery_mode`):
#     der Wechsel über dem Budget wird durch EINEN Write in den sicheren
#     Zustand ersetzt (Wallbox: Solar, sonst Sperren; Akku: Passiv);
#     danach bis Mitternacht nur noch Writes in diesen Zustand.
#   * Ausgenommen: Akku-Sollwert, Wallbox-Ladestrom und -Phasen.
WRITE_BUDGET_CHANGES_PER_DAY = 24

# Manuelle Übersteuerung: erkennt der AUTO-Hold
# einen Drift, der NICHT von uns stammt (kein eigener Service-Call auf
# der Entity in den letzten LOCAL_OVERRIDE_GRACE_S), gilt das als
# absichtlicher Nutzer-Eingriff → das Gerät wird für
# LOCAL_OVERRIDE_HOLD_S pausiert (Hold beendet, keine neuen Writes)
# und der Zustand ans Backend gemeldet (`local_override`-Flag →
# /me/health). Danach übernimmt Crowdergy automatisch wieder
# (Self-Heal-Loop / nächster MPC-Tick). NUR im AUTO-Hold scharf — der
# ALWAYS-Modus existiert genau für Geräte, deren HA-State die Realität
# NICHT abbildet (Kostal-Register mit Auto-Reset): dort ist eine
# Abweichung kein Nutzereingriff.
LOCAL_OVERRIDE_HOLD_S = 7200
LOCAL_OVERRIDE_GRACE_S = 30

# CN: der eigene `sensor`-Platform-Mirror
# (Crowdergy_Current Power / State of Charge) wurde entfernt — er
# doppelte nur die schon vorhandenen Integrations-Entities des Users
# (siehe project-memory „HA-Entity-Generierung"). Der Steuer-Switch
# (Crowdergy AI) und das Liveness-`binary_sensor` (crowdergy_connected)
# bleiben, weil sie in HA echte, sonst nicht vorhandene Funktion tragen.
PLATFORMS = ["switch", "binary_sensor"]

# ── Auto-Mapping (Phase 1) ────────────────────────────────────────────
# v3.1: erster Schritt im Config-Flow ist eine Wahl zwischen
# „Manuelles Setup" (klassischer Pfad, alle Entities einzeln) und
# „Auto-Setup" (Heuristik scannt HA, schlägt Devices + Slots vor;
# User bestätigt). Per ConfigEntry fix gewählt — wer wechseln will,
# entfernt die Integration und legt sie neu an.
CONF_SETUP_MODE = "setup_mode"
SETUP_MODE_MANUAL = "manual"
SETUP_MODE_AUTO = "auto"

# Confidence-Schwellen für die Heuristik (im entity_mapper):
# ≥ HEURISTIC_ACCEPT = sicher pre-fill, kein „prüfen"-Marker.
# < HEURISTIC_REJECT = unklar, zeigt „bitte prüfen" oder skippt den
#   Slot komplett.
# dazwischen = pre-fill mit Marker, in Phase 2 zusätzlich an LLM weiter.
HEURISTIC_ACCEPT = 0.80
HEURISTIC_REJECT = 0.40

# Phase-2-Gate (v3.2.0): Backend-LLM-Fallback ist aktiv. Wenn die
# Heuristik Slots offen lässt UND der Backend-Endpoint einen Anthropic-
# Key konfiguriert hat, wird Claude Haiku 4.5 die Restmenge versuchen
# zu klassifizieren. Kill-Switch falls man rein deterministisch laufen
# will: hier auf False setzen.
MAPPING_LLM_ENABLED = True
LLM_MIN_CONFIDENCE = 0.5

# ── Box-Consent (Crowdergy Box, Phase 4, 2026-06-10) ──────────────────
# Enforcement-Flags in den Config-Entry-OPTIONS (nicht data): der
# box-manager schreibt sie über den Service `box_set_consent`, der
# Coordinator gated damit Telemetrie-Push und Remote-Steuerung.
# Default True (= Flag fehlt): Self-Hosted-Installationen ohne
# Box-Manager verhalten sich exakt wie bisher.
OPT_CONSENT_TELEMETRY = "consent_telemetry"
OPT_CONSENT_REMOTE_CONTROL = "consent_remote_control"

# ── Box-Mapping-Allowlist (E-6 / CN-10, 2026-06-11) ───────────────────
# Security-Model #5 der Box: nur whitelisted Energiedaten verlassen die
# Box. Bis v3.22 schützte hier nur eine 4-Domain-Blocklist (camera /
# person / device_tracker / media_player) — als Privacy-Appliance ist
# das zu schwach (jede neue HA-Domain wäre per Default erlaubt). Ab
# v3.23 gilt Default-DENY: pro Mapping-Slot ist nur eine explizite
# Allowlist von HA-Domains zugelassen.
# Die erlaubten Domains pro Slot sind direkt aus den authoritativen
# Quellen abgeleitet, damit echte Presets (inkl. dem live-verifizierten
# KOSTAL-Plenticore-Mapping) NICHT brechen:
#   * Read-Slots  → der EntitySelector im interaktiven Config-Flow
#     (`config_flow._ENTITY_SELECTORS`) erlaubt durchweg nur
#     `sensor` (+ `binary_sensor` bei vehicle_status).
#   * Control-Slots → exakt die Domains, die die Apply-Pfade im
#     Coordinator tatsächlich schreiben können
#     (`_write_entity_control`, `_apply_charge_mode`,
#     `_apply_battery_setpoint`; der Raum-Sollwert #341 geht über
#     `_write_entity_control`).
# device_class wird BEWUSST nicht zusätzlich geprüft: sie steht beim
# headless `box_add_device` (nur slot→entity_id) gar nicht zur Verfügung
# und würde echte Presets aussperren. Domain-Ebene reicht für das
# Privacy-Ziel (keine Kamera-/Personen-/Tracker-/Media-Entity im
# Telemetrie- oder Steuer-Pfad).

# Read-only Slots: nur Sensor-Domains.
_READ_SENSOR = frozenset({"sensor"})
# vehicle_status darf zusätzlich binary_sensor sein (siehe Selector).
_READ_SENSOR_OR_BINARY = frozenset({"sensor", "binary_sensor"})
# entity_control: alle Domains die `_write_entity_control` dispatchen kann.
_CONTROL_DOMAINS = frozenset({
    "switch", "input_boolean", "light", "fan",
    "number", "input_number", "select", "input_select",
    "climate", "water_heater",
})
# Battery-Mode / Charge-Mode (Lademodus): Select-artig.
_SELECT_DOMAINS = frozenset({"select", "input_select"})
# Battery-Power-Setpoint: Number-artig.
_NUMBER_DOMAINS = frozenset({"number", "input_number"})
# ECO-Sollwert: Ziel-Temperatur via number.set_value bzw.
# climate/water_heater.set_temperature.
_ECO_SETPOINT_DOMAINS = frozenset({
    "number", "input_number", "climate", "water_heater",
})
# (#152) Wirkungs-Kontrolle: der gefahrene Sollwert kann als Sensor
# (Stiebel ISG), als Number oder als Select (Modus-artige Geraete)
# vorliegen. Reiner Lese-Slot.
_EFFECTIVE_DOMAINS = frozenset({
    "sensor", "number", "input_number", "select", "input_select",
})

# Slot-Key → erlaubte HA-Domains. Default-DENY: ein Slot, der hier nicht
# steht, wird im box_add_device abgelehnt (kein stilles Durchwinken
# unbekannter Mapping-Ziele). Werte-/Flag-Slots (value_*, *_invert_sign,
# shares_hardware_with) tragen KEINE entity_id und werden im
# box_services-Check übersprungen (Punkt enthält → Domain-Check).
MAPPABLE_ENTITY_DOMAINS: dict[str, frozenset[str]] = {
    # ── Read-Slots ──
    CONF_ENTITY_POWER: _READ_SENSOR,
    CONF_ENTITY_POWER_2: _READ_SENSOR,
    CONF_ENTITY_SOC: _READ_SENSOR,
    CONF_ENTITY_ENERGY_TOTAL: _READ_SENSOR,
    CONF_ENTITY_ENERGY_DISCHARGED_TOTAL: _READ_SENSOR,
    CONF_ENTITY_VORLAUF_TEMP: _READ_SENSOR,
    # Hausverbrauchs-Flow-Sensoren (#42) — reine Read-Power-Sensoren.
    CONF_ENTITY_HC_PV_POWER: _READ_SENSOR,
    CONF_ENTITY_HC_BATTERY_POWER: _READ_SENSOR,
    CONF_ENTITY_HC_GRID_POWER: _READ_SENSOR,
    CONF_ENTITY_PV_TO_BATTERY_POWER: _READ_SENSOR,
    CONF_ENTITY_OUTDOOR_TEMP: _READ_SENSOR,
    CONF_ENTITY_VEHICLE_STATUS: _READ_SENSOR_OR_BINARY,
    # current_temp: Sensor-Pfad ODER climate/water_heater (climate-first
    # Onboarding kopiert die climate-/water_heater-Entity hierher).
    CONF_ENTITY_CURRENT_TEMP: frozenset(
        {"sensor", "climate", "water_heater"}
    ),
    # ── Control-Slots ──
    CONF_ENTITY_CONTROL: _CONTROL_DOMAINS,
    CONF_ENTITY_COOL_CONTROL: _CONTROL_DOMAINS,
    CONF_ENTITY_CHARGE_MODE: _SELECT_DOMAINS,
    CONF_ENTITY_WALLBOX_CHARGE_CURRENT: _NUMBER_DOMAINS,
    CONF_ENTITY_WALLBOX_PHASE_MODE: _SELECT_DOMAINS,
    CONF_ENTITY_BATTERY_MODE: _SELECT_DOMAINS,
    CONF_ENTITY_BATTERY_POWER_SETPOINT: _NUMBER_DOMAINS,
    # Zweiter Sollwert (Komfort/ECO-WPs) — geschrieben wie entity_control.
    CONF_ENTITY_CONTROL_ECO: _ECO_SETPOINT_DOMAINS,
    # (#152) Wirkungs-Kontrolle: reiner LESE-Slot — der gefahrene
    # Sollwert wird nur verglichen, nie geschrieben.
    CONF_ENTITY_EFFECTIVE_SETPOINT: _EFFECTIVE_DOMAINS,
    # Climate-first Form-Felder: collapsen beim Speichern auf
    # entity_control, dürfen aber als Roh-Mapping-Ziel rein.
    CONF_ENTITY_CLIMATE: frozenset({"climate"}),
    CONF_ENTITY_WATER_HEATER: frozenset({"water_heater"}),
}
