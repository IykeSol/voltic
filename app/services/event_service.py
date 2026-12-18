"""Unusual-usage events layered on top of a meter's simulated readings.

Two sources:

* Background events: each meter gets its own random history of incidents
  (an AC left on overnight, a peak-time surge, a fridge compressor fault).
  They are seeded by meter + date, so a given day always has the same events,
  different meters see different ones, and new ones appear as days pass.
* Simulated events: the user triggers one from the dashboard. These are saved
  in the database, land on the current hour, and cost real balance.
"""

from __future__ import annotations

import hashlib
import random
from datetime import datetime, timedelta

from app.config import settings
from app.database.db import get_conn
from app.services import profile_service

KINDS = ("night", "spike", "fault")

# kWh added on top of normal usage for one hour, per kind.
_KWH_RANGE = {"night": (3.2, 4.2), "spike": (2.8, 3.8), "fault": (2.5, 3.4)}

# Chance that any given day carries a background event (~3-4 per 3 weeks).
_DAILY_EVENT_CHANCE = 0.18
# Every meter shows at least this many background events in its window.
_MIN_EVENTS = 2

LABELS = {
    "night": "Night usage",
    "spike": "Consumption spike",
    "fault": "Appliance fault",
}


def _rng(*parts: str) -> random.Random:
    key = "|".join(parts).encode()
    return random.Random(int(hashlib.md5(key).hexdigest()[:12], 16))


def _hour_for(kind: str, rng: random.Random) -> int:
    if kind == "night":
        return rng.randint(0, 4)
    if kind == "spike":
        return rng.choice([13, 14, 18, 19, 20, 21])
    return rng.randint(9, 17)  # fault


def background_events(meter_id: str, dates: list[str], now: datetime) -> list[dict]:
    """Deterministic random events for this meter over the given dates."""
    today = now.strftime("%Y-%m-%d")

    def make(date: str, tag: str) -> dict | None:
        rng = _rng(meter_id, date, tag)
        kind = rng.choices(KINDS, weights=(0.45, 0.35, 0.20))[0]
        hour = _hour_for(kind, rng)
        if date == today and hour > now.hour:
            return None  # never place an event in the future
        lo, hi = _KWH_RANGE[kind]
        return {"date": date, "hour": hour, "kind": kind,
                "kwh": round(rng.uniform(lo, hi), 4), "source": "background"}

    out = []
    for date in dates:
        if _rng(meter_id, date, "bg-roll").random() < _DAILY_EVENT_CHANCE:
            ev = make(date, "bg")
            if ev:
                out.append(ev)

    # Quiet meters still get a couple of incidents. Dates are ranked by a
    # per-date hash, so the picks stay put as the window slides forward.
    if len(out) < _MIN_EVENTS:
        used = {e["date"] for e in out}
        ranked = sorted((d for d in dates[:-1] if d not in used),
                        key=lambda d: _rng(meter_id, d, "floor").random())
        for date in ranked:
            if len(out) >= _MIN_EVENTS:
                break
            ev = make(date, "floor")
            if ev:
                out.append(ev)
    return out


def simulated_events(meter_id: str, since: str) -> list[dict]:
    with get_conn() as conn:
        rows = conn.execute(
            """SELECT date, hour, kind, kwh FROM simulated_events
               WHERE meter_id = ? AND date >= ? ORDER BY id DESC LIMIT 50""",
            (meter_id, since),
        ).fetchall()
    return [{**dict(r), "source": "simulated"} for r in rows]


def _slot_for(kind: str, now: datetime, taken: set[tuple[str, int]]) -> tuple[str, int]:
    """Pick a free date/hour for a new simulated event (never in the future).

    Night events go in the small hours; daytime kinds go on the latest daytime
    hour (6:00 or later) so the detector reads them for what they are. Each
    event gets its own hour so two simulations never merge into one reading.
    """
    day = now.replace(minute=0, second=0, microsecond=0)
    for back in range(0, 24 * 14):
        t = day - timedelta(hours=back)
        ok = t.hour <= 4 if kind == "night" else t.hour >= 6
        if not ok:
            continue
        slot = (t.strftime("%Y-%m-%d"), t.hour)
        if slot not in taken:
            return slot
    return now.strftime("%Y-%m-%d"), now.hour


def simulate(meter_id: str, kind: str) -> dict | None:
    """Record a simulated event and charge its energy cost to the balance."""
    prof = profile_service.get_profile(meter_id)
    if not prof:
        return None

    now = datetime.now()
    taken = {(e["date"], int(e["hour"]))
             for e in simulated_events(meter_id, (now - timedelta(days=15)).strftime("%Y-%m-%d"))}
    date, hour = _slot_for(kind, now, taken)
    lo, hi = _KWH_RANGE[kind]
    kwh = round(random.uniform(lo, hi), 4)

    tariff = settings.TARIFF_BY_INCOME.get(str(prof["income_level"]), settings.DEFAULT_TARIFF)
    cost = round(kwh * tariff, 2)
    profile_service.settle_balance(meter_id)
    balance = profile_service.deduct(meter_id, cost)

    with get_conn() as conn:
        conn.execute(
            """INSERT INTO simulated_events (meter_id, date, hour, kind, kwh, created_at)
               VALUES (?,?,?,?,?,?)""",
            (meter_id, date, hour, kind, kwh, datetime.utcnow().isoformat()),
        )
    return {"kind": kind, "label": LABELS[kind], "date": date, "hour": hour,
            "kwh": kwh, "cost": cost, "balance": balance}


def clear_simulated(meter_id: str) -> int:
    with get_conn() as conn:
        n = conn.execute(
            "SELECT COUNT(*) AS n FROM simulated_events WHERE meter_id = ?", (meter_id,)
        ).fetchone()["n"]
        conn.execute("DELETE FROM simulated_events WHERE meter_id = ?", (meter_id,))
    return int(n or 0)


def apply_events(rows: list[dict], meter_id: str, now: datetime) -> None:
    """Add background + simulated events onto hourly rows in place."""
    if not rows:
        return
    index = {(r["date"], r["hour"]): r for r in rows}
    dates = sorted({r["date"] for r in rows})
    events = background_events(meter_id, dates, now) + simulated_events(meter_id, dates[0])
    for ev in events:
        r = index.get((ev["date"], int(ev["hour"])))
        if r is None:
            continue
        kind = ev["kind"]
        if kind == "night":
            r["ac_usage_hours"] = round(min(1.0, r["ac_usage_hours"] + 0.35), 3)
        elif kind == "spike":
            r["ac_usage_hours"] = 1.0
            r["washing_machine_usage"] = 0.95
        elif kind == "fault":
            r["fridge_usage"] = 1.0
        r["units_consumed_kwh"] = round(r["units_consumed_kwh"] + float(ev["kwh"]), 4)
        r["anomaly"] = 1
