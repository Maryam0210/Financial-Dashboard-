"""
DayCover - Pay-Per-Day Micro Insurance (Python prototype)
=========================================================

Run locally:
    pip install -r requirements.txt
    streamlit run app.py

What this prototype demonstrates
--------------------------------
Customer side
  * Cover Wallet (simulated JazzCash / Easypaisa / card top-ups)
  * Risk-based pricing engine:
        Daily Premium = Sum Insured x Base Rate x Risk Multiplier x Duration Discount
  * Smart Cover Modes (Device, Ride, Travel, Event)
  * Pause / resume / cancel cover, 3-step guided claims
  * Safe Days streak, DayCover Score (300-900) and premium discounts
  * Parametric micro-claims (heavy rain, flight delay) paid automatically
  * Community Risk Pools (Takaful-style) with month-end surplus cashback
  * Break-even savings calculator and rule-based smart suggestions

Insurer / admin side
  * Rule-based fraud checks and a claim review queue
  * Earned vs unearned premium, claims reserve, income statement,
    loss / expense / combined ratios
  * Monte Carlo solvency stress test
  * Simulated clock ("advance day") and demo data loader

Everything external (payments, weather, flight data, identity checks) is
SIMULATED. All rates, probabilities and multipliers are illustrative
assumptions, not actuarial figures.

Admin PIN: set the DAYCOVER_ADMIN_PIN environment variable (default: admin123).
Database file: daycover.db (override with DAYCOVER_DB).
"""

import hashlib
import json
import os
import random
import re
import sqlite3
from contextlib import contextmanager
from datetime import date, timedelta

import numpy as np
import pandas as pd
import streamlit as st

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
DB_PATH = os.environ.get("DAYCOVER_DB", "daycover.db")
ADMIN_PIN = os.environ.get("DAYCOVER_ADMIN_PIN", "admin123")

PRODUCTS = {
    "Phone Cover": {
        "mode": "Device Mode",
        "covers": "Theft and screen damage for a phone or laptop",
        "base_rate": 0.0005,  # share of sum insured charged per day
        "default_sum": 80_000, "min_sum": 20_000, "max_sum": 300_000,
        "claim_types": {"Theft": "standard", "Screen damage": "standard"},
    },
    "Ride Safety": {
        "mode": "Ride Mode",
        "covers": "Accident medical costs and income loss while riding",
        "base_rate": 0.0003,
        "default_sum": 150_000, "min_sum": 50_000, "max_sum": 500_000,
        "claim_types": {
            "Accident medical costs": "standard",
            "Income loss (heavy rain)": "parametric_rain",
        },
    },
    "Travel Cover": {
        "mode": "Travel Mode",
        "covers": "Medical emergencies, flight delay and lost baggage",
        "base_rate": 0.0006,
        "default_sum": 300_000, "min_sum": 100_000, "max_sum": 1_000_000,
        "claim_types": {
            "Medical emergency": "standard",
            "Lost baggage": "standard",
            "Flight delay (3h+)": "parametric_flight",
        },
    },
    "Event Cover": {
        "mode": "Event Mode",
        "covers": "Cancellation or damage for a wedding, concert or sports day",
        "base_rate": 0.0005,
        "default_sum": 500_000, "min_sum": 100_000, "max_sum": 2_000_000,
        "claim_types": {"Event cancellation": "standard", "Damage": "standard"},
    },
}

CITY_FACTOR = {
    "Karachi": 1.15, "Lahore": 1.10, "Peshawar": 1.10, "Quetta": 1.05,
    "Islamabad": 1.00, "Rawalpindi": 1.00, "Faisalabad": 1.00, "Multan": 1.00,
}
ACTIVITY_FACTOR = {"Low": 0.90, "Normal": 1.00, "High": 1.25}
WEATHER_FACTOR = {"Clear": 1.00, "Rain": 1.15, "Storm / Flood warning": 1.35}
TIME_FACTOR = {"Daytime": 1.00, "Night": 1.15}

AUTO_APPROVE_LIMIT = 10_000      # standard claims up to this are auto-approved
HIGH_VALUE_LIMIT = 50_000        # standard claims above this are flagged
PARAMETRIC_PAYOUT = {"parametric_rain": 1_500, "parametric_flight": 5_000}
RAIN_TRIGGER_MM = 30
FLIGHT_TRIGGER_HOURS = 3

MOCK_FLIGHTS = {  # simulated flight-status feed: flight -> delay in hours
    "PK-301 Karachi to Lahore": 4.5,
    "PK-303 Karachi to Islamabad": 0.0,
    "PK-305 Lahore to Karachi": 3.2,
    "PA-200 Islamabad to Karachi": 1.0,
}

POOL_OPERATOR_FEE = 0.10      # operator (wakala) fee on pool contributions
POOL_RESERVE_PCT = 0.10       # share of contributions sent to the pool reserve
POOL_CASHBACK_SHARE = 0.70    # share of distributable surplus paid to members
DEFAULT_POOLS = ["Hostel Block A", "Rider Group Karachi", "Office Team"]

FLAG_TEXT = {
    "TOO_SOON": "Claim filed on the same day the cover was bought",
    "FREQUENT_CLAIMS": "Three or more claims within 30 days",
    "DUPLICATE_EVIDENCE": "Same photo/document already used in another claim",
    "HIGH_VALUE": f"Claim above Rs {HIGH_VALUE_LIMIT:,}",
}

PAYMENT_METHODS = ["JazzCash (simulated)", "Easypaisa (simulated)", "Debit/Credit card (simulated)"]

# ---------------------------------------------------------------------------
# Database layer (SQLite)
# ---------------------------------------------------------------------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL, phone TEXT NOT NULL, cnic TEXT NOT NULL, city TEXT NOT NULL,
    wallet REAL NOT NULL DEFAULT 0,
    streak INTEGER NOT NULL DEFAULT 0,
    period_safe_days INTEGER NOT NULL DEFAULT 0,
    topups INTEGER NOT NULL DEFAULT 0,
    pool_id INTEGER,
    created_on TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS pools (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    fund REAL NOT NULL DEFAULT 0,
    reserve REAL NOT NULL DEFAULT 0,
    qard REAL NOT NULL DEFAULT 0,
    operator_fees REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS pool_distributions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    pool_id INTEGER NOT NULL, dist_date TEXT NOT NULL,
    distributable REAL NOT NULL, cashback REAL NOT NULL,
    to_reserve REAL NOT NULL, qard_repaid REAL NOT NULL, members INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS policies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL, product TEXT NOT NULL,
    sum_insured REAL NOT NULL, days INTEGER NOT NULL,
    days_elapsed INTEGER NOT NULL DEFAULT 0,
    daily_premium REAL NOT NULL, total_premium REAL NOT NULL,
    refunded REAL NOT NULL DEFAULT 0,
    start_date TEXT NOT NULL, end_date TEXT NOT NULL, paused_since TEXT,
    status TEXT NOT NULL, pool_id INTEGER, factors TEXT, created_on TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS claims (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL, policy_id INTEGER NOT NULL,
    claim_type TEXT NOT NULL, kind TEXT NOT NULL,
    incident_date TEXT NOT NULL, filed_on TEXT NOT NULL,
    amount_claimed REAL NOT NULL, payout REAL NOT NULL DEFAULT 0,
    status TEXT NOT NULL, reason TEXT, flags TEXT,
    evidence_hash TEXT, evidence_name TEXT,
    decided_by TEXT, decided_on TEXT
);
CREATE TABLE IF NOT EXISTS wallet_tx (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL, tx_date TEXT NOT NULL,
    kind TEXT NOT NULL, amount REAL NOT NULL, note TEXT
);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


@contextmanager
def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db():
    with get_db() as conn:
        conn.executescript(SCHEMA)
        if conn.execute("SELECT COUNT(*) FROM pools").fetchone()[0] == 0:
            conn.executemany("INSERT INTO pools(name) VALUES (?)", [(n,) for n in DEFAULT_POOLS])
        if conn.execute("SELECT 1 FROM settings WHERE key='sim_date'").fetchone() is None:
            conn.execute("INSERT INTO settings(key, value) VALUES ('sim_date', ?)",
                         (date.today().isoformat(),))


def reset_db():
    if os.path.exists(DB_PATH):
        os.remove(DB_PATH)
    init_db()


def d2s(d):
    return d.isoformat()


def s2d(s):
    return date.fromisoformat(s)


def get_sim_date(conn):
    return s2d(conn.execute("SELECT value FROM settings WHERE key='sim_date'").fetchone()[0])


def rs(x):
    return f"Rs {x:,.2f}"


# ---------------------------------------------------------------------------
# Simulated external data
# ---------------------------------------------------------------------------
def mock_weather(d):
    """Deterministic fake weather feed for a given date."""
    rng = random.Random(d.toordinal())
    r = rng.random()
    if r < 0.60:
        return {"condition": "Clear", "rain_mm": round(rng.uniform(0, 2), 1)}
    if r < 0.88:
        return {"condition": "Rain", "rain_mm": round(rng.uniform(5, 28), 1)}
    return {"condition": "Storm / Flood warning", "rain_mm": round(rng.uniform(30, 90), 1)}


# ---------------------------------------------------------------------------
# Rewards: DayCover Score, Safe Days discount
# ---------------------------------------------------------------------------
def compute_score(streak, approved_claims, topups):
    """Behaviour score from 300 to 900 (new customers start at 600)."""
    score = 600 + min(streak, 60) * 3 + min(topups, 6) * 10 - min(approved_claims, 3) * 75
    return int(max(300, min(900, score)))


def score_factor(score):
    """Score 300 -> 1.15 (riskier), 600 -> 1.00, 900 -> 0.85 (safer)."""
    return 1.15 - (score - 300) / 600 * 0.30


def safe_days_discount(streak):
    """0.5% per claim-free covered day, capped at 15%."""
    return min(streak, 30) * 0.005


def user_stats(conn, user):
    approved = conn.execute(
        "SELECT COUNT(*) FROM claims WHERE user_id=? AND status='approved'", (user["id"],)
    ).fetchone()[0]
    return approved, compute_score(user["streak"], approved, user["topups"])


# ---------------------------------------------------------------------------
# Pricing engine
# ---------------------------------------------------------------------------
def duration_discount(days):
    if days >= 14:
        return 0.85
    if days >= 7:
        return 0.90
    if days >= 3:
        return 0.95
    return 1.00


def quote(product, sum_insured, days, city, activity, weather, time_of_day,
          approved_claims=0, score=600, streak=0):
    """Risk-based quote.

    Daily Premium = Sum Insured x Base Rate x Risk Multiplier x Duration Discount
    (then reduced by the Safe Days reward discount).
    """
    base_daily = sum_insured * PRODUCTS[product]["base_rate"]
    factors = {
        "City": CITY_FACTOR.get(city, 1.0),
        "Activity level": ACTIVITY_FACTOR[activity],
        "Weather": WEATHER_FACTOR[weather],
        "Time of day": TIME_FACTOR[time_of_day],
        "Claim history": min(1.0 + 0.10 * approved_claims, 1.30),
        "DayCover Score": round(score_factor(score), 3),
    }
    risk = 1.0
    for v in factors.values():
        risk *= v
    risk = round(min(max(risk, 0.70), 3.00), 3)
    dur = duration_discount(days)
    reward = round(1 - safe_days_discount(streak), 3)
    daily = round(base_daily * risk * dur * reward, 2)
    return {
        "base_daily": round(base_daily, 2), "factors": factors, "risk": risk,
        "duration_discount": dur, "safe_days_factor": reward,
        "daily": daily, "total": round(daily * days, 2), "days": days,
    }


def quote_for_user(conn, user, product, sum_insured, days, city, activity, weather, time_of_day):
    approved, score = user_stats(conn, user)
    return quote(product, sum_insured, days, city, activity, weather, time_of_day,
                 approved, score, user["streak"])


# ---------------------------------------------------------------------------
# Users and wallet
# ---------------------------------------------------------------------------
def wallet_add(conn, user_id, amount, kind, note):
    conn.execute("UPDATE users SET wallet = ROUND(wallet + ?, 2) WHERE id=?", (amount, user_id))
    conn.execute(
        "INSERT INTO wallet_tx(user_id, tx_date, kind, amount, note) VALUES (?,?,?,?,?)",
        (user_id, d2s(get_sim_date(conn)), kind, round(amount, 2), note),
    )


def create_user(name, phone, cnic, city):
    name, phone, cnic = name.strip(), phone.strip(), cnic.strip()
    if len(name) < 2:
        return False, "Please enter your full name."
    if not re.fullmatch(r"03\d{2}-?\d{7}", phone):
        return False, "Phone must look like 0300-1234567."
    if not re.fullmatch(r"\d{5}-\d{7}-\d", cnic):
        return False, "CNIC must look like 35202-1234567-1 (use a dummy number)."
    with get_db() as conn:
        cur = conn.execute(
            "INSERT INTO users(name, phone, cnic, city, created_on) VALUES (?,?,?,?,?)",
            (name, phone, cnic, city, d2s(get_sim_date(conn))),
        )
        return True, cur.lastrowid


def top_up(user_id, amount, method):
    if amount < 100 or amount > 100_000:
        return False, "Top-up must be between Rs 100 and Rs 100,000."
    with get_db() as conn:
        wallet_add(conn, user_id, amount, "top-up", f"Top-up via {method}")
        conn.execute("UPDATE users SET topups = topups + 1 WHERE id=?", (user_id,))
    return True, f"{rs(amount)} added to your Cover Wallet."


def join_pool(user_id, pool_id):
    with get_db() as conn:
        user = conn.execute("SELECT pool_id FROM users WHERE id=?", (user_id,)).fetchone()
        if user["pool_id"]:
            return False, "You are already in a pool."
        conn.execute("UPDATE users SET pool_id=? WHERE id=?", (pool_id, user_id))
    return True, "You joined the pool."


# ---------------------------------------------------------------------------
# Policies
# ---------------------------------------------------------------------------
def buy_policy(user_id, product, sum_insured, days, q, use_pool):
    with get_db() as conn:
        user = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        if user is None:
            return False, "Customer not found."
        dup = conn.execute(
            "SELECT 1 FROM policies WHERE user_id=? AND product=? AND status IN ('active','paused')",
            (user_id, product),
        ).fetchone()
        if dup:
            return False, f"You already have an active or paused {product} policy."
        total = q["total"]
        if user["wallet"] + 1e-9 < total:
            return False, f"Insufficient wallet balance. Need {rs(total)}, you have {rs(user['wallet'])}."
        pool_id = user["pool_id"] if (use_pool and user["pool_id"]) else None
        start = get_sim_date(conn)
        end = start + timedelta(days=days - 1)
        cur = conn.execute(
            """INSERT INTO policies(user_id, product, sum_insured, days, daily_premium,
               total_premium, start_date, end_date, status, pool_id, factors, created_on)
               VALUES (?,?,?,?,?,?,?,?, 'active', ?, ?, ?)""",
            (user_id, product, sum_insured, days, q["daily"], total, d2s(start), d2s(end),
             pool_id, json.dumps(q["factors"]), d2s(start)),
        )
        pid = cur.lastrowid
        wallet_add(conn, user_id, -total, "premium", f"Policy #{pid}: {product} for {days} day(s)")
        if pool_id:
            fee = round(total * POOL_OPERATOR_FEE, 2)
            res = round(total * POOL_RESERVE_PCT, 2)
            conn.execute(
                "UPDATE pools SET fund=fund+?, reserve=reserve+?, operator_fees=operator_fees+? WHERE id=?",
                (round(total - fee - res, 2), res, fee, pool_id),
            )
        return True, (f"Policy #{pid} is active from {d2s(start)} to {d2s(end)}. "
                      f"{rs(total)} was reserved and is earned day by day.")


def pause_policy(policy_id, user_id):
    with get_db() as conn:
        pol = conn.execute("SELECT * FROM policies WHERE id=? AND user_id=?", (policy_id, user_id)).fetchone()
        if pol is None or pol["status"] != "active":
            return False, "Only an active policy can be paused."
        conn.execute("UPDATE policies SET status='paused', paused_since=? WHERE id=?",
                     (d2s(get_sim_date(conn)), policy_id))
    return True, "Cover paused. No days are used while paused, and there is no cover."


def resume_policy(policy_id, user_id):
    with get_db() as conn:
        pol = conn.execute("SELECT * FROM policies WHERE id=? AND user_id=?", (policy_id, user_id)).fetchone()
        if pol is None or pol["status"] != "paused":
            return False, "Only a paused policy can be resumed."
        today = get_sim_date(conn)
        gap = (today - s2d(pol["paused_since"])).days
        new_end = s2d(pol["end_date"]) + timedelta(days=gap)
        conn.execute("UPDATE policies SET status='active', paused_since=NULL, end_date=? WHERE id=?",
                     (d2s(new_end), policy_id))
    return True, "Cover resumed. Your end date was extended by the paused days."


def cancel_policy(policy_id, user_id):
    with get_db() as conn:
        pol = conn.execute("SELECT * FROM policies WHERE id=? AND user_id=?", (policy_id, user_id)).fetchone()
        if pol is None or pol["status"] not in ("active", "paused"):
            return False, "Only an active or paused policy can be cancelled."
        if pol["pool_id"]:
            return False, "Pool contributions are non-refundable in this prototype. You can pause instead."
        earned = pol["daily_premium"] * pol["days_elapsed"]
        refund = round(max(pol["total_premium"] - earned - pol["refunded"], 0), 2)
        conn.execute("UPDATE policies SET status='cancelled', refunded=refunded+? WHERE id=?", (refund, policy_id))
        if refund > 0:
            wallet_add(conn, user_id, refund, "refund", f"Refund of unused days, policy #{policy_id}")
    return True, f"Policy cancelled. Unused premium of {rs(refund)} was refunded to your wallet."


def advance_days(n=1):
    """Move the simulated clock forward. Policies earn premium and Safe Days accrue."""
    with get_db() as conn:
        for _ in range(n):
            today = get_sim_date(conn)
            covered_users = set()
            for pol in conn.execute("SELECT * FROM policies WHERE status='active'").fetchall():
                covered_users.add(pol["user_id"])
                elapsed = pol["days_elapsed"] + 1
                status = "expired" if elapsed >= pol["days"] else "active"
                conn.execute("UPDATE policies SET days_elapsed=?, status=? WHERE id=?",
                             (elapsed, status, pol["id"]))
            for uid in covered_users:
                claimed_today = conn.execute(
                    "SELECT 1 FROM claims WHERE user_id=? AND filed_on=? AND status!='rejected'",
                    (uid, d2s(today)),
                ).fetchone()
                if not claimed_today:
                    conn.execute(
                        "UPDATE users SET streak=streak+1, period_safe_days=period_safe_days+1 WHERE id=?",
                        (uid,),
                    )
            conn.execute("UPDATE settings SET value=? WHERE key='sim_date'",
                         (d2s(today + timedelta(days=1)),))


# ---------------------------------------------------------------------------
# Claims: decision rules, fraud flags, payouts
# ---------------------------------------------------------------------------
def take_from_pool(conn, pool_id, amount):
    """Pay a claim from the pool fund, then its reserve, then a qard hasan (interest-free loan)."""
    pool = conn.execute("SELECT * FROM pools WHERE id=?", (pool_id,)).fetchone()
    from_fund = min(max(pool["fund"], 0), amount)
    remaining = amount - from_fund
    from_reserve = min(max(pool["reserve"], 0), remaining)
    qard = remaining - from_reserve
    conn.execute("UPDATE pools SET fund=fund-?, reserve=reserve-?, qard=qard+? WHERE id=?",
                 (from_fund, from_reserve, qard, pool_id))


def _insert_claim(conn, user_id, pol, claim_type, kind, incident, today, amount, status, reason,
                  flags, ev_hash, ev_name):
    cur = conn.execute(
        """INSERT INTO claims(user_id, policy_id, claim_type, kind, incident_date, filed_on,
           amount_claimed, status, reason, flags, evidence_hash, evidence_name)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        (user_id, pol["id"], claim_type, kind, d2s(incident), d2s(today), amount, status,
         reason, ",".join(flags), ev_hash, ev_name),
    )
    return cur.lastrowid


def _pay_claim(conn, claim_id, pol, payout, decided_by, reason=None):
    today = get_sim_date(conn)
    wallet_add(conn, pol["user_id"], payout, "claim payout", f"Claim #{claim_id} on policy #{pol['id']}")
    if pol["pool_id"]:
        take_from_pool(conn, pol["pool_id"], payout)
    conn.execute("UPDATE users SET streak=0 WHERE id=?", (pol["user_id"],))
    sets = "status='approved', payout=?, decided_by=?, decided_on=?"
    params = [payout, decided_by, d2s(today)]
    if reason:
        sets += ", reason=?"
        params.append(reason)
    conn.execute(f"UPDATE claims SET {sets} WHERE id=?", params + [claim_id])


def file_claim(user_id, policy_id, claim_type, incident, amount=0.0,
               evidence=None, evidence_name=None, flight=None):
    """Run the full claim decision flow. Returns a dict with status, payout and reason."""
    with get_db() as conn:
        today = get_sim_date(conn)
        pol = conn.execute("SELECT * FROM policies WHERE id=? AND user_id=?", (policy_id, user_id)).fetchone()
        if pol is None:
            return {"status": "rejected", "payout": 0, "reason": "Policy not found.", "flags": []}
        kind = PRODUCTS[pol["product"]]["claim_types"].get(claim_type)
        if kind is None:
            return {"status": "rejected", "payout": 0, "reason": "Claim type is not covered by this product.", "flags": []}
        ev_hash = hashlib.sha256(evidence).hexdigest() if evidence else None

        def reject(reason, amt=amount):
            cid = _insert_claim(conn, user_id, pol, claim_type, kind, incident, today, amt,
                                "rejected", reason, [], ev_hash, evidence_name)
            return {"id": cid, "status": "rejected", "payout": 0, "reason": reason, "flags": []}

        # 1. Cover window checks
        start, end = s2d(pol["start_date"]), s2d(pol["end_date"])
        if pol["status"] == "cancelled":
            return reject("Policy was cancelled.")
        if pol["status"] == "paused":
            return reject("Policy is paused, so there is no cover right now.")
        if incident < start or incident > min(today, end):
            return reject(f"Incident date is outside the cover period ({d2s(start)} to {d2s(end)}).")

        # 2. Claim-type rules
        if kind == "parametric_rain":
            w = mock_weather(incident)
            if w["rain_mm"] < RAIN_TRIGGER_MM:
                return reject(f"Rainfall on {d2s(incident)} was {w['rain_mm']:.0f} mm, below the "
                              f"{RAIN_TRIGGER_MM} mm trigger.", PARAMETRIC_PAYOUT[kind])
            amount = PARAMETRIC_PAYOUT[kind]
        elif kind == "parametric_flight":
            delay = MOCK_FLIGHTS.get(flight)
            if delay is None or delay < FLIGHT_TRIGGER_HOURS:
                return reject(f"Flight delay was {delay or 0:.1f} h, below the "
                              f"{FLIGHT_TRIGGER_HOURS} h trigger.", PARAMETRIC_PAYOUT[kind])
            amount = PARAMETRIC_PAYOUT[kind]
        else:
            if amount <= 0 or amount > pol["sum_insured"]:
                return reject(f"Claimed amount must be between Rs 1 and the sum insured ({rs(pol['sum_insured'])}).")
            if not evidence:
                return reject("A photo or document is required as evidence for this claim.")

        if kind != "standard":
            dup = conn.execute(
                "SELECT 1 FROM claims WHERE policy_id=? AND claim_type=? AND incident_date=? AND status!='rejected'",
                (policy_id, claim_type, d2s(incident)),
            ).fetchone()
            if dup:
                return reject("This event has already been claimed on this policy.")

        # 3. Fraud rules
        flags = []
        if pol["start_date"] == d2s(today):
            flags.append("TOO_SOON")
        recent = conn.execute(
            "SELECT COUNT(*) FROM claims WHERE user_id=? AND status!='rejected' AND filed_on>=?",
            (user_id, d2s(today - timedelta(days=30))),
        ).fetchone()[0]
        if recent >= 2:
            flags.append("FREQUENT_CLAIMS")
        if ev_hash and conn.execute("SELECT 1 FROM claims WHERE evidence_hash=?", (ev_hash,)).fetchone():
            flags.append("DUPLICATE_EVIDENCE")
        if kind == "standard" and amount > HIGH_VALUE_LIMIT:
            flags.append("HIGH_VALUE")

        # 4. Decision
        if flags:
            status = "under_review"
            reason = "Flagged for manual review: " + "; ".join(FLAG_TEXT[f] for f in flags) + "."
        elif kind != "standard":
            status, reason = "approved", "Parametric trigger met: automatic payout, no paperwork."
        elif amount <= AUTO_APPROVE_LIMIT:
            status, reason = "approved", "Small claim passed all checks: auto-approved."
        else:
            status = "under_review"
            reason = f"Amount is above the Rs {AUTO_APPROVE_LIMIT:,} auto-approval limit: sent to review."

        cid = _insert_claim(conn, user_id, pol, claim_type, kind, incident, today, amount,
                            "under_review", reason, flags, ev_hash, evidence_name)
        payout = 0
        if status == "approved":
            payout = min(amount, pol["sum_insured"])
            _pay_claim(conn, cid, pol, payout, "auto", reason)
        return {"id": cid, "status": status, "payout": payout, "reason": reason, "flags": flags}


def decide_claim(claim_id, approve, note=""):
    with get_db() as conn:
        c = conn.execute("SELECT * FROM claims WHERE id=?", (claim_id,)).fetchone()
        if c is None or c["status"] != "under_review":
            return False, "This claim is not waiting for review."
        pol = conn.execute("SELECT * FROM policies WHERE id=?", (c["policy_id"],)).fetchone()
        if approve:
            payout = min(c["amount_claimed"], pol["sum_insured"])
            _pay_claim(conn, claim_id, pol, payout, "admin", note or "Approved after manual review.")
            return True, f"Claim #{claim_id} approved. {rs(payout)} paid."
        conn.execute("UPDATE claims SET status='rejected', reason=?, decided_by='admin', decided_on=? WHERE id=?",
                     (note or "Rejected after manual review.", d2s(get_sim_date(conn)), claim_id))
        return True, f"Claim #{claim_id} rejected."


# ---------------------------------------------------------------------------
# Takaful-style community pools
# ---------------------------------------------------------------------------
def pool_retained_unearned(conn, pool_id):
    """Pool share of premiums for cover days that have not been served yet."""
    share = 1 - POOL_OPERATOR_FEE - POOL_RESERVE_PCT
    rows = conn.execute(
        "SELECT daily_premium, days, days_elapsed FROM policies WHERE pool_id=? AND status IN ('active','paused')",
        (pool_id,),
    ).fetchall()
    return sum((r["days"] - r["days_elapsed"]) * r["daily_premium"] * share for r in rows)


def distribute_surplus(pool_id):
    """Month-end settlement: repay qard, keep unearned funds, share surplus by Safe Days."""
    with get_db() as conn:
        pool = conn.execute("SELECT * FROM pools WHERE id=?", (pool_id,)).fetchone()
        members = conn.execute("SELECT * FROM users WHERE pool_id=?", (pool_id,)).fetchall()
        fund = pool["fund"]
        repay = min(pool["qard"], max(fund, 0))
        fund -= repay
        retained = pool_retained_unearned(conn, pool_id)
        distributable = round(max(fund - retained, 0), 2)
        cashback = round(distributable * POOL_CASHBACK_SHARE, 2)
        to_reserve = round(distributable - cashback, 2)
        shares = []
        if cashback > 0 and members:
            total_days = sum(m["period_safe_days"] for m in members)
            for m in members:
                w = (m["period_safe_days"] / total_days) if total_days > 0 else 1 / len(members)
                amt = round(cashback * w, 2)
                shares.append((m["name"], m["period_safe_days"], amt))
                if amt > 0:
                    wallet_add(conn, m["id"], amt, "pool cashback", f"Surplus cashback from {pool['name']}")
        conn.execute(
            "UPDATE pools SET fund=?, reserve=reserve+?, qard=qard-? WHERE id=?",
            (round(fund - cashback - to_reserve, 2), to_reserve, repay, pool_id),
        )
        conn.execute("UPDATE users SET period_safe_days=0 WHERE pool_id=?", (pool_id,))
        conn.execute(
            """INSERT INTO pool_distributions(pool_id, dist_date, distributable, cashback, to_reserve,
               qard_repaid, members) VALUES (?,?,?,?,?,?,?)""",
            (pool_id, d2s(get_sim_date(conn)), distributable, cashback, to_reserve, repay, len(members)),
        )
    return {"distributable": distributable, "cashback": cashback, "to_reserve": to_reserve,
            "qard_repaid": repay, "retained": round(retained, 2), "shares": shares}


# ---------------------------------------------------------------------------
# Insurer financial statements (conventional book)
# ---------------------------------------------------------------------------
def financial_summary(conn, commission_pct=0.10, opex_pct=0.08):
    pols = conn.execute("SELECT * FROM policies WHERE pool_id IS NULL").fetchall()
    written = sum(p["total_premium"] for p in pols)
    refunded = sum(p["refunded"] for p in pols)
    earned = sum(p["daily_premium"] * p["days_elapsed"] for p in pols)
    unearned = max(written - refunded - earned, 0)
    claims_paid = conn.execute(
        """SELECT COALESCE(SUM(c.payout),0) FROM claims c JOIN policies p ON p.id=c.policy_id
           WHERE p.pool_id IS NULL AND c.status='approved'"""
    ).fetchone()[0]
    claims_reserve = conn.execute(
        """SELECT COALESCE(SUM(MIN(c.amount_claimed, p.sum_insured)),0) FROM claims c
           JOIN policies p ON p.id=c.policy_id WHERE p.pool_id IS NULL AND c.status='under_review'"""
    ).fetchone()[0]
    incurred = claims_paid + claims_reserve
    commission = earned * commission_pct
    opex = earned * opex_pct
    profit = earned - incurred - commission - opex
    ratio = lambda x: (x / earned) if earned > 0 else 0.0
    fees = conn.execute("SELECT COALESCE(SUM(operator_fees),0) FROM pools").fetchone()[0]
    return {
        "written": written, "refunded": refunded, "earned": earned, "unearned": unearned,
        "claims_paid": claims_paid, "claims_reserve": claims_reserve, "incurred": incurred,
        "commission": commission, "opex": opex, "profit": profit,
        "loss_ratio": ratio(incurred), "expense_ratio": ratio(commission + opex),
        "combined_ratio": ratio(incurred + commission + opex), "operator_fees": fees,
        "policies": pols,
    }


# ---------------------------------------------------------------------------
# Monte Carlo solvency stress test
# ---------------------------------------------------------------------------
SCENARIOS = {  # name: (claim frequency x, claim severity x, premium x)
    "Normal month": (1.0, 1.0, 1.0),
    "Flood month (2.5x claims, 1.2x severity)": (2.5, 1.2, 1.0),
    "Claims doubled": (2.0, 1.0, 1.0),
    "Premiums cut by 15%": (1.0, 1.0, 0.85),
}


def run_stress_test(n_policies, days, claim_prob, avg_claim, avg_daily_premium, reserve,
                    freq_mult=1.0, sev_mult=1.0, prem_mult=1.0, n_sims=1000, seed=42):
    """Simulate n_sims random months. A month is solvent if premiums + reserve >= claims."""
    rng = np.random.default_rng(seed)
    policy_days = int(n_policies * days)
    p = float(min(max(claim_prob * freq_mult, 0.0), 1.0))
    counts = rng.binomial(policy_days, p, size=n_sims)
    safe_counts = np.where(counts > 0, counts, 1)
    claims = np.where(counts > 0, rng.gamma(safe_counts, avg_claim * sev_mult), 0.0)
    premiums = policy_days * avg_daily_premium * prem_mult
    ending = premiums + reserve - claims
    return {
        "solvency_pct": float((ending >= 0).mean() * 100),
        "avg_loss_ratio": float(claims.mean() / premiums) if premiums > 0 else 0.0,
        "mean_ending": float(ending.mean()),
        "p5_ending": float(np.percentile(ending, 5)),
        "premiums": float(premiums),
        "ending": ending,
    }


# ---------------------------------------------------------------------------
# Rule-based smart suggestions
# ---------------------------------------------------------------------------
def smart_suggestions(user, active_products, weather, streak):
    tips = []
    if weather["condition"] != "Clear" and "Ride Safety" not in active_products:
        tips.append(f"Weather today is '{weather['condition']}'. If you ride today, consider turning on Ride Safety cover.")
    if not active_products:
        tips.append("You have no active cover. Pick a mode in 'Buy cover' for just the days you need.")
    if active_products and user["wallet"] < 200:
        tips.append("Your Cover Wallet is low. Top up so you can renew cover easily.")
    if 0 < streak < 30:
        tips.append(f"You are on a {streak}-day Safe Days streak. Each claim-free day lowers your premium by 0.5% (max 15%).")
    if streak >= 30:
        tips.append("Maximum Safe Days discount reached (15%). Keep your streak going!")
    return tips


# ---------------------------------------------------------------------------
# Demo data
# ---------------------------------------------------------------------------
def seed_demo_data():
    with get_db() as conn:
        if conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] > 0:
            return False, "Demo data can only be loaded into an empty database."
        pools = {r["name"]: r["id"] for r in conn.execute("SELECT id, name FROM pools")}
    people = [
        ("Ayesha Khan", "0300-1234567", "35202-1234567-1", "Lahore", "Hostel Block A"),
        ("Hina Raza", "0321-3456789", "61101-3456789-5", "Islamabad", "Hostel Block A"),
        ("Bilal Ahmed", "0312-2345678", "42101-2345678-3", "Karachi", "Rider Group Karachi"),
        ("Usman Tariq", "0333-4567890", "42201-4567890-7", "Karachi", "Rider Group Karachi"),
        ("Sana Malik", "0345-5678901", "37405-5678901-9", "Rawalpindi", None),
        ("Omar Farooq", "0301-6789012", "35201-6789012-3", "Lahore", None),
    ]
    ids = {}
    for name, phone, cnic, city, pool in people:
        ok, uid = create_user(name, phone, cnic, city)
        ids[name] = uid
        top_up(uid, 5000, PAYMENT_METHODS[0])
        if pool:
            join_pool(uid, pools[pool])

    plan = [  # (user, product, days, use_pool)
        ("Ayesha Khan", "Phone Cover", 14, True), ("Hina Raza", "Travel Cover", 7, True),
        ("Bilal Ahmed", "Ride Safety", 10, True), ("Usman Tariq", "Ride Safety", 10, True),
        ("Sana Malik", "Phone Cover", 14, False), ("Sana Malik", "Travel Cover", 14, False),
        ("Sana Malik", "Event Cover", 7, False), ("Omar Farooq", "Travel Cover", 14, False),
        ("Omar Farooq", "Ride Safety", 14, False), ("Omar Farooq", "Phone Cover", 10, False),
    ]
    for name, product, days, use_pool in plan:
        with get_db() as conn:
            user = conn.execute("SELECT * FROM users WHERE id=?", (ids[name],)).fetchone()
            p = PRODUCTS[product]
            q = quote_for_user(conn, user, product, p["default_sum"], days, user["city"],
                               "Normal", "Clear", "Daytime")
        buy_policy(ids[name], product, p["default_sum"], days, q, use_pool)

    advance_days(3)
    with get_db() as conn:
        today = get_sim_date(conn)
        pol = lambda uid, prod: conn.execute(
            "SELECT * FROM policies WHERE user_id=? AND product=?", (uid, prod)).fetchone()
        a_phone = pol(ids["Ayesha Khan"], "Phone Cover")
        u_ride = pol(ids["Usman Tariq"], "Ride Safety")
        h_trav = pol(ids["Hina Raza"], "Travel Cover")
        s_phone = pol(ids["Sana Malik"], "Phone Cover")
    file_claim(ids["Ayesha Khan"], a_phone["id"], "Screen damage", today - timedelta(days=1), 6500, b"demo-photo-1", "cracked_screen.jpg")
    file_claim(ids["Usman Tariq"], u_ride["id"], "Accident medical costs", today - timedelta(days=1), 65000, b"demo-photo-2", "x-ray.jpg")
    file_claim(ids["Hina Raza"], h_trav["id"], "Flight delay (3h+)", today - timedelta(days=1), 0, None, None, "PK-301 Karachi to Lahore")
    file_claim(ids["Sana Malik"], s_phone["id"], "Theft", today - timedelta(days=1), 3000, b"demo-photo-1", "police_report.jpg")
    advance_days(4)
    return True, "Demo data loaded: 6 customers, 12 policies, 4 claims and 7 simulated days."


# ---------------------------------------------------------------------------
# Streamlit UI helpers
# ---------------------------------------------------------------------------
def flash(kind, msg):
    st.session_state["flash"] = (kind, msg)


def show_flash():
    item = st.session_state.pop("flash", None)
    if item:
        getattr(st, item[0])(item[1])


def report(ok, msg):
    flash("success" if ok else "error", msg)


# ---------------------------------------------------------------------------
# Customer portal
# ---------------------------------------------------------------------------
def register_form():
    st.subheader("Create your DayCover account")
    st.caption("Demo only: use a dummy CNIC. Nothing is verified or sent anywhere.")
    with st.form("register"):
        name = st.text_input("Full name")
        phone = st.text_input("Phone", placeholder="0300-1234567")
        cnic = st.text_input("CNIC (dummy)", placeholder="35202-1234567-1")
        city = st.selectbox("City", list(CITY_FACTOR))
        if st.form_submit_button("Sign up"):
            ok, res = create_user(name, phone, cnic, city)
            if ok:
                flash("success", "Account created. Select yourself in the sidebar and top up your wallet.")
                st.rerun()
            else:
                st.error(res)


def customer_portal():
    with get_db() as conn:
        users = conn.execute("SELECT id, name FROM users ORDER BY id").fetchall()
    options = ["+ Register new customer"] + [f"{u['id']} - {u['name']}" for u in users]
    choice = st.sidebar.selectbox("Customer", options, index=1 if users else 0, key="customer_choice")
    if choice not in options or choice.startswith("+"):
        register_form()
        return
    uid = int(choice.split(" - ")[0])
    with get_db() as conn:
        user = conn.execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    st.header(f"Welcome, {user['name']}")
    tabs = st.tabs(["Dashboard", "Buy cover", "My policies", "File a claim", "Wallet",
                    "Community pool", "Savings calculator"])
    with tabs[0]:
        tab_dashboard(user)
    with tabs[1]:
        tab_buy(user)
    with tabs[2]:
        tab_policies(user)
    with tabs[3]:
        tab_claims(user)
    with tabs[4]:
        tab_wallet(user)
    with tabs[5]:
        tab_pool(user)
    with tabs[6]:
        tab_savings(user)


def tab_dashboard(user):
    with get_db() as conn:
        approved, score = user_stats(conn, user)
        today = get_sim_date(conn)
        active = conn.execute("SELECT * FROM policies WHERE user_id=? AND status IN ('active','paused')",
                              (user["id"],)).fetchall()
    weather = mock_weather(today)
    c = st.columns(4)
    c[0].metric("Cover Wallet", rs(user["wallet"]))
    c[1].metric("Safe Days streak", f"{user['streak']} days")
    c[2].metric("DayCover Score", score, help="300-900. Higher score means lower premiums.")
    c[3].metric("Active policies", sum(1 for p in active if p["status"] == "active"))
    st.caption(f"Simulated date: {d2s(today)} | Weather (simulated): {weather['condition']}, {weather['rain_mm']:.0f} mm rain")
    st.progress(min(user["streak"], 30) / 30,
                text=f"Safe Days discount: {safe_days_discount(user['streak']) * 100:.1f}% (max 15% at 30 days)")
    for tip in smart_suggestions(user, [p["product"] for p in active if p["status"] == "active"],
                                 weather, user["streak"]):
        st.info(tip)
    st.subheader("Current cover")
    if active:
        st.dataframe(pd.DataFrame([{
            "Policy": p["id"], "Product": p["product"], "Status": p["status"],
            "Sum insured": rs(p["sum_insured"]), "Days used": f"{p['days_elapsed']}/{p['days']}",
            "Ends": p["end_date"], "Funding": "Takaful pool" if p["pool_id"] else "Conventional",
        } for p in active]), hide_index=True)
    else:
        st.write("No active cover right now.")


def tab_buy(user):
    st.subheader("Choose a cover mode")
    product = st.selectbox("Cover mode", list(PRODUCTS),
                           format_func=lambda k: f"{PRODUCTS[k]['mode']}: {k}", key="buy_product")
    p = PRODUCTS[product]
    st.caption(f"Covers: {p['covers']}")
    with get_db() as conn:
        today = get_sim_date(conn)
    weather = mock_weather(today)
    w_options = list(WEATHER_FACTOR)
    c1, c2 = st.columns(2)
    sum_insured = c1.number_input("Sum insured (Rs)", p["min_sum"], p["max_sum"], p["default_sum"],
                                  step=5_000, key=f"sum_{product}")
    days = c2.number_input("Number of days", 1, 30, 7, key="buy_days")
    cities = list(CITY_FACTOR)
    c3, c4, c5, c6 = st.columns(4)
    city = c3.selectbox("City", cities, index=cities.index(user["city"]) if user["city"] in cities else 0)
    activity = c4.selectbox("Activity level", list(ACTIVITY_FACTOR), index=1)
    wx = c5.selectbox("Weather", w_options, index=w_options.index(weather["condition"]),
                      help="Pre-filled from today's simulated weather feed.")
    tod = c6.selectbox("Time of day", list(TIME_FACTOR))
    with get_db() as conn:
        q = quote_for_user(conn, user, product, float(sum_insured), int(days), city, activity, wx, tod)

    st.markdown("**Live quote**")
    m = st.columns(3)
    m[0].metric("Daily premium", rs(q["daily"]))
    m[1].metric(f"Total for {days} day(s)", rs(q["total"]))
    m[2].metric("Your wallet", rs(user["wallet"]))
    rows = [("Base daily premium (sum insured x base rate)", rs(q["base_daily"]))]
    rows += [(f"Risk factor: {k}", f"x {v:.3f}") for k, v in q["factors"].items()]
    rows += [("Risk multiplier (product of factors, capped 0.70-3.00)", f"x {q['risk']:.3f}"),
             ("Duration discount", f"x {q['duration_discount']:.2f}"),
             ("Safe Days reward", f"x {q['safe_days_factor']:.3f}"),
             ("Daily premium", rs(q["daily"]))]
    with st.expander("Why is the price this much?", expanded=True):
        st.dataframe(pd.DataFrame(rows, columns=["Step", "Value"]), hide_index=True)

    use_pool = False
    if user["pool_id"]:
        use_pool = st.checkbox("Buy through my Takaful community pool", value=True,
                               help="Contributions are pooled; surplus is returned as cashback.")
    if st.button("Activate cover", type="primary"):
        report(*buy_policy(user["id"], product, float(sum_insured), int(days), q, use_pool))
        st.rerun()


def tab_policies(user):
    with get_db() as conn:
        pols = conn.execute("SELECT * FROM policies WHERE user_id=? ORDER BY id DESC", (user["id"],)).fetchall()
    if not pols:
        st.write("You have no policies yet.")
        return
    for p in pols:
        earned = p["daily_premium"] * p["days_elapsed"]
        title = f"Policy #{p['id']}: {p['product']} ({p['status']})"
        with st.expander(title, expanded=p["status"] in ("active", "paused")):
            st.write(f"**Period:** {p['start_date']} to {p['end_date']} | **Days used:** {p['days_elapsed']}/{p['days']}")
            st.write(f"**Sum insured:** {rs(p['sum_insured'])} | **Daily premium:** {rs(p['daily_premium'])} | "
                     f"**Total:** {rs(p['total_premium'])} | **Earned so far:** {rs(earned)}")
            st.write(f"**Funding:** {'Takaful community pool' if p['pool_id'] else 'Conventional'}")
            if p["status"] in ("active", "paused"):
                b = st.columns(3)
                if p["status"] == "active" and b[0].button("Pause cover", key=f"pause_{p['id']}"):
                    report(*pause_policy(p["id"], user["id"]))
                    st.rerun()
                if p["status"] == "paused" and b[0].button("Resume cover", key=f"resume_{p['id']}"):
                    report(*resume_policy(p["id"], user["id"]))
                    st.rerun()
                if b[1].button("Cancel and refund unused days", key=f"cancel_{p['id']}"):
                    report(*cancel_policy(p["id"], user["id"]))
                    st.rerun()


def tab_claims(user):
    st.subheader("File a claim in 3 steps")
    with get_db() as conn:
        pols = conn.execute("SELECT * FROM policies WHERE user_id=? AND status IN ('active','paused','expired') "
                            "ORDER BY id DESC", (user["id"],)).fetchall()
        today = get_sim_date(conn)
    if not pols:
        st.write("You need a policy before you can claim.")
    else:
        pmap = {f"#{p['id']} {p['product']} ({p['status']})": p for p in pols}
        st.markdown("**Step 1: Choose the policy and what happened**")
        pol = pmap[st.selectbox("Policy", list(pmap))]
        ctypes = list(PRODUCTS[pol["product"]]["claim_types"])
        ctype = st.selectbox("Incident type", ctypes)
        kind = PRODUCTS[pol["product"]]["claim_types"][ctype]
        start, end = s2d(pol["start_date"]), s2d(pol["end_date"])
        upper = max(min(today, end), start)
        incident = st.date_input("Incident date", value=upper, min_value=start, max_value=upper)

        st.markdown("**Step 2: Details and proof**")
        amount, evidence, flight = 0.0, None, None
        if kind == "parametric_rain":
            w = mock_weather(incident)
            st.info(f"Parametric claim: pays a fixed {rs(PARAMETRIC_PAYOUT[kind])} if rainfall is at least "
                    f"{RAIN_TRIGGER_MM} mm. Simulated rainfall on {d2s(incident)}: {w['rain_mm']:.0f} mm. No paperwork needed.")
        elif kind == "parametric_flight":
            flight = st.selectbox("Flight (simulated flight-status feed)", list(MOCK_FLIGHTS),
                                  format_func=lambda f: f"{f}: delayed {MOCK_FLIGHTS[f]:.1f} h")
            st.info(f"Parametric claim: pays a fixed {rs(PARAMETRIC_PAYOUT[kind])} if the delay is "
                    f"{FLIGHT_TRIGGER_HOURS} h or more. No paperwork needed.")
        else:
            amount = st.number_input("Claimed amount (Rs)", 0.0, float(pol["sum_insured"]), 0.0, step=500.0)
            up = st.file_uploader("Upload a photo or document as proof", type=["png", "jpg", "jpeg", "pdf"])
            if up is not None:
                evidence = up.getvalue()
                st.session_state["ev_name"] = up.name

        st.markdown("**Step 3: Submit**")
        if st.button("Submit claim", type="primary"):
            res = file_claim(user["id"], pol["id"], ctype, incident, float(amount), evidence,
                             st.session_state.get("ev_name") if evidence else None, flight)
            if res["status"] == "approved":
                flash("success", f"Approved. {rs(res['payout'])} paid to your wallet. {res['reason']}")
            elif res["status"] == "under_review":
                flash("warning", f"Sent for review. {res['reason']}")
            else:
                flash("error", f"Rejected. {res['reason']}")
            st.rerun()
    st.subheader("My claims")
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM claims WHERE user_id=? ORDER BY id DESC", (user["id"],)).fetchall()
    if rows:
        st.dataframe(pd.DataFrame([{
            "Claim": r["id"], "Policy": r["policy_id"], "Type": r["claim_type"], "Incident": r["incident_date"],
            "Claimed": rs(r["amount_claimed"]), "Paid": rs(r["payout"]), "Status": r["status"],
            "Reason": r["reason"],
        } for r in rows]), hide_index=True)
    else:
        st.write("No claims yet.")


def tab_wallet(user):
    st.subheader("Top up your Cover Wallet (simulated)")
    c1, c2 = st.columns(2)
    amount = c1.number_input("Amount (Rs)", 100, 100_000, 1000, step=100)
    method = c2.selectbox("Payment method", PAYMENT_METHODS)
    if st.button("Top up"):
        report(*top_up(user["id"], float(amount), method))
        st.rerun()
    st.subheader("Transactions")
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM wallet_tx WHERE user_id=? ORDER BY id DESC", (user["id"],)).fetchall()
    if rows:
        st.dataframe(pd.DataFrame([{"Date": r["tx_date"], "Type": r["kind"], "Amount": rs(r["amount"]),
                                    "Note": r["note"]} for r in rows]), hide_index=True)


def tab_pool(user):
    st.subheader("Community risk pool (Takaful-style)")
    st.write("Members pool their contributions. Claims are paid from the pool. At month end, any surplus "
             f"is returned as cashback ({int(POOL_CASHBACK_SHARE * 100)}%), shared by Safe Days. "
             f"The rest goes to the reserve. Operator fee: {int(POOL_OPERATOR_FEE * 100)}%, "
             f"reserve contribution: {int(POOL_RESERVE_PCT * 100)}%.")
    with get_db() as conn:
        pools = conn.execute("SELECT * FROM pools ORDER BY id").fetchall()
        mine = conn.execute("SELECT * FROM pools WHERE id=?", (user["pool_id"],)).fetchone() if user["pool_id"] else None
        members = conn.execute("SELECT name, streak, period_safe_days FROM users WHERE pool_id=?",
                               (user["pool_id"],)).fetchall() if mine else []
    if mine:
        st.success(f"You are a member of: {mine['name']}")
        c = st.columns(3)
        c[0].metric("Pool fund", rs(mine["fund"]))
        c[1].metric("Reserve", rs(mine["reserve"]))
        c[2].metric("Members", len(members))
        st.dataframe(pd.DataFrame([{"Member": m["name"], "Safe Days this period": m["period_safe_days"],
                                    "Current streak": m["streak"]} for m in members]), hide_index=True)
    else:
        names = {p["id"]: p["name"] for p in pools}
        choice = st.selectbox("Pick a pool to join", list(names), format_func=lambda i: names[i])
        if st.button("Join pool"):
            report(*join_pool(user["id"], choice))
            st.rerun()


def tab_savings(user):
    st.subheader("Break-even savings calculator")
    product = st.selectbox("Product", list(PRODUCTS), key="sav_product")
    p = PRODUCTS[product]
    c1, c2, c3 = st.columns(3)
    sum_insured = c1.number_input("Sum insured (Rs)", p["min_sum"], p["max_sum"], p["default_sum"], step=5_000,
                                  key=f"sav_sum_{product}")
    days_needed = c2.slider("Days per year you need cover", 1, 365, 30)
    yearly = c3.number_input("Traditional yearly premium (Rs)", 0, 1_000_000, int(sum_insured * 0.05), step=100,
                             help="Assumption: 5% of the sum insured. Replace with a real quote.")
    with get_db() as conn:
        q = quote_for_user(conn, user, product, float(sum_insured), 7, user["city"], "Normal", "Clear", "Daytime")
    daily = q["daily"]
    cost = daily * days_needed
    breakeven = (yearly / daily) if daily > 0 else 0
    m = st.columns(3)
    m[0].metric("DayCover cost per year", rs(cost))
    m[1].metric("Traditional yearly policy", rs(yearly))
    m[2].metric("Break-even", f"{breakeven:.0f} days")
    if cost < yearly:
        st.success(f"You would save {rs(yearly - cost)} a year. DayCover stays cheaper until you need "
                   f"more than {breakeven:.0f} cover days.")
    else:
        st.warning(f"At {days_needed} days a year, a yearly policy is cheaper by {rs(cost - yearly)}.")
    st.caption(f"Daily price used: {rs(daily)} (normal conditions, your city and score, 7-day booking).")


# ---------------------------------------------------------------------------
# Admin portal
# ---------------------------------------------------------------------------
def admin_portal():
    pin = st.sidebar.text_input("Admin PIN", type="password")
    if pin != ADMIN_PIN:
        st.warning("Enter the admin PIN in the sidebar. (Set DAYCOVER_ADMIN_PIN; the default is admin123.)")
        return
    st.header("Insurer dashboard")
    tabs = st.tabs(["Overview", "Claims review", "Financials", "Takaful pools", "Stress test", "Simulation and data"])
    with tabs[0]:
        admin_overview()
    with tabs[1]:
        admin_claims()
    with tabs[2]:
        admin_financials()
    with tabs[3]:
        admin_pools()
    with tabs[4]:
        admin_stress()
    with tabs[5]:
        admin_data()


def admin_overview():
    with get_db() as conn:
        n_users = conn.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        n_active = conn.execute("SELECT COUNT(*) FROM policies WHERE status='active'").fetchone()[0]
        n_pols = conn.execute("SELECT COUNT(*) FROM policies").fetchone()[0]
        written = conn.execute("SELECT COALESCE(SUM(total_premium - refunded),0) FROM policies").fetchone()[0]
        paid = conn.execute("SELECT COALESCE(SUM(payout),0) FROM claims WHERE status='approved'").fetchone()[0]
        pending = conn.execute("SELECT COUNT(*) FROM claims WHERE status='under_review'").fetchone()[0]
        n_claims = conn.execute("SELECT COUNT(*) FROM claims").fetchone()[0]
        by_product = conn.execute(
            "SELECT product, COUNT(*) n, SUM(total_premium) prem FROM policies GROUP BY product").fetchall()
    c = st.columns(4)
    c[0].metric("Customers", n_users)
    c[1].metric("Active policies", n_active, f"{n_pols} total")
    c[2].metric("Premiums collected (net of refunds)", rs(written))
    c[3].metric("Claims paid", rs(paid))
    c = st.columns(3)
    c[0].metric("Claims filed", n_claims)
    c[1].metric("Claims awaiting review", pending)
    c[2].metric("Paid / collected", f"{(paid / written * 100) if written else 0:.1f}%")
    if by_product:
        st.subheader("Premiums by product")
        st.bar_chart(pd.DataFrame(by_product, columns=["product", "policies", "premium"]).set_index("product")["premium"])


def admin_claims():
    with get_db() as conn:
        queue = conn.execute(
            """SELECT c.*, u.name AS customer FROM claims c JOIN users u ON u.id=c.user_id
               WHERE c.status='under_review' ORDER BY c.id""").fetchall()
        allc = conn.execute(
            """SELECT c.*, u.name AS customer FROM claims c JOIN users u ON u.id=c.user_id
               ORDER BY c.id DESC""").fetchall()
    st.subheader("Review queue")
    if not queue:
        st.write("No claims are waiting for review.")
    else:
        st.dataframe(pd.DataFrame([{
            "Claim": r["id"], "Customer": r["customer"], "Type": r["claim_type"],
            "Amount": rs(r["amount_claimed"]), "Flags": r["flags"] or "-", "Evidence": r["evidence_name"] or "-",
            "Why": r["reason"],
        } for r in queue]), hide_index=True)
        cid = st.selectbox("Select claim", [r["id"] for r in queue])
        note = st.text_input("Decision note (optional)")
        b = st.columns(2)
        if b[0].button("Approve and pay", type="primary"):
            report(*decide_claim(cid, True, note))
            st.rerun()
        if b[1].button("Reject"):
            report(*decide_claim(cid, False, note))
            st.rerun()
    st.subheader("All claims and fraud flags")
    if allc:
        st.dataframe(pd.DataFrame([{
            "Claim": r["id"], "Customer": r["customer"], "Type": r["claim_type"], "Status": r["status"],
            "Claimed": rs(r["amount_claimed"]), "Paid": rs(r["payout"]), "Flags": r["flags"] or "-",
            "Decided by": r["decided_by"] or "-", "Reason": r["reason"],
        } for r in allc]), hide_index=True)
    with st.expander("Fraud rules in this prototype"):
        for k, v in FLAG_TEXT.items():
            st.write(f"- **{k}**: {v}. Flagged claims are never auto-approved.")


def admin_financials():
    st.write("Statements for the **conventional book**. Takaful pool policies are shown on the pools tab.")
    c1, c2 = st.columns(2)
    commission_pct = c1.slider("Acquisition commission (% of earned premium)", 0, 30, 10) / 100
    opex_pct = c2.slider("Operating expenses (% of earned premium)", 0, 30, 8) / 100
    with get_db() as conn:
        f = financial_summary(conn, commission_pct, opex_pct)
    st.subheader("Premium recognition (accrual basis)")
    c = st.columns(4)
    c[0].metric("Premium written", rs(f["written"]))
    c[1].metric("Earned premium", rs(f["earned"]))
    c[2].metric("Unearned premium (liability)", rs(f["unearned"]))
    c[3].metric("Claims reserve (pending)", rs(f["claims_reserve"]))
    st.subheader("Income statement")
    st.table(pd.DataFrame([
        ("Earned premium", rs(f["earned"])),
        ("Claims paid", rs(-f["claims_paid"])),
        ("Change in claims reserve (pending claims)", rs(-f["claims_reserve"])),
        (f"Acquisition commission ({commission_pct * 100:.0f}%)", rs(-f["commission"])),
        (f"Operating expenses ({opex_pct * 100:.0f}%)", rs(-f["opex"])),
        ("Underwriting profit / (loss)", rs(f["profit"])),
    ], columns=["Item", "Amount"]).set_index("Item"))
    st.subheader("Key ratios")
    c = st.columns(3)
    c[0].metric("Loss ratio", f"{f['loss_ratio'] * 100:.1f}%", help="(Claims paid + reserved) / earned premium")
    c[1].metric("Expense ratio", f"{f['expense_ratio'] * 100:.1f}%")
    c[2].metric("Combined ratio", f"{f['combined_ratio'] * 100:.1f}%", help="Below 100% means underwriting profit")
    if f["earned"] > 0:
        (st.success if f["combined_ratio"] < 1 else st.error)(
            "Combined ratio is below 100%: the book is making an underwriting profit." if f["combined_ratio"] < 1
            else "Combined ratio is above 100%: the book is losing money on underwriting.")
    st.write(f"Takaful operator fee income (from pools): {rs(f['operator_fees'])}")
    st.subheader("Premium schedule by policy")
    if f["policies"]:
        st.dataframe(pd.DataFrame([{
            "Policy": p["id"], "Product": p["product"], "Status": p["status"], "Written": rs(p["total_premium"]),
            "Earned": rs(p["daily_premium"] * p["days_elapsed"]),
            "Refunded": rs(p["refunded"]),
            "Unearned": rs(max(p["total_premium"] - p["refunded"] - p["daily_premium"] * p["days_elapsed"], 0)),
        } for p in f["policies"]]), hide_index=True)
    else:
        st.write("No conventional policies yet.")


def admin_pools():
    with get_db() as conn:
        pools = conn.execute("SELECT * FROM pools ORDER BY id").fetchall()
        rows = []
        for p in pools:
            n = conn.execute("SELECT COUNT(*) FROM users WHERE pool_id=?", (p["id"],)).fetchone()[0]
            paid = conn.execute(
                """SELECT COALESCE(SUM(c.payout),0) FROM claims c JOIN policies pol ON pol.id=c.policy_id
                   WHERE pol.pool_id=? AND c.status='approved'""", (p["id"],)).fetchone()[0]
            retained = pool_retained_unearned(conn, p["id"])
            rows.append((p, n, paid, retained))
        dists = conn.execute(
            """SELECT d.*, p.name FROM pool_distributions d JOIN pools p ON p.id=d.pool_id
               ORDER BY d.id DESC""").fetchall()
    st.dataframe(pd.DataFrame([{
        "Pool": p["name"], "Members": n, "Fund": rs(p["fund"]), "Reserve": rs(p["reserve"]),
        "Claims paid": rs(paid), "Unearned (kept in fund)": rs(ret), "Qard hasan owed": rs(p["qard"]),
        "Operator fees": rs(p["operator_fees"]),
    } for p, n, paid, ret in rows]), hide_index=True)
    st.caption("A qard hasan is an interest-free loan from the operator when claims exceed the fund and reserve.")
    st.subheader("Month-end settlement")
    names = {p["id"]: p["name"] for p in pools}
    choice = st.selectbox("Pool", list(names), format_func=lambda i: names[i], key="settle_pool")
    if st.button("Run month-end settlement"):
        r = distribute_surplus(choice)
        if r["cashback"] > 0:
            flash("success", f"Distributed {rs(r['cashback'])} cashback to members and moved "
                             f"{rs(r['to_reserve'])} to the reserve. {rs(r['retained'])} stays for unserved cover days.")
        else:
            flash("info", "No distributable surplus this period. Safe Days counters were reset.")
        st.rerun()
    st.subheader("Settlement history")
    if dists:
        st.dataframe(pd.DataFrame([{
            "Date": d["dist_date"], "Pool": d["name"], "Distributable surplus": rs(d["distributable"]),
            "Cashback": rs(d["cashback"]), "To reserve": rs(d["to_reserve"]),
            "Qard repaid": rs(d["qard_repaid"]), "Members": d["members"],
        } for d in dists]), hide_index=True)
    else:
        st.write("No settlements yet.")


def admin_stress():
    st.write("Simulates 1,000 random months of claims to test whether premiums plus reserve can cover them. "
             "Inputs are assumptions, not real data.")
    c1, c2, c3 = st.columns(3)
    n_policies = c1.number_input("Active policies per day", 10, 100_000, 500, step=50)
    claim_prob = c2.number_input("Claim probability per policy-day", 0.0001, 0.05, 0.003, step=0.0005, format="%.4f")
    avg_claim = c3.number_input("Average claim size (Rs)", 500, 500_000, 15_000, step=500)
    c4, c5, c6 = st.columns(3)
    avg_prem = c4.number_input("Average daily premium (Rs)", 5.0, 1000.0, 55.0, step=5.0)
    reserve = c5.number_input("Reserve fund (Rs)", 0, 50_000_000, 100_000, step=10_000)
    days = c6.number_input("Days in month", 28, 31, 30)
    scenario = st.selectbox("Scenario", list(SCENARIOS))
    fm, sm, pm = SCENARIOS[scenario]
    r = run_stress_test(n_policies, days, claim_prob, avg_claim, avg_prem, reserve, fm, sm, pm)
    c = st.columns(4)
    c[0].metric("Months solvent", f"{r['solvency_pct']:.1f}%")
    c[1].metric("Average loss ratio", f"{r['avg_loss_ratio'] * 100:.0f}%")
    c[2].metric("Average ending balance", rs(r["mean_ending"]))
    c[3].metric("Worst 5% ending balance", rs(r["p5_ending"]))
    st.write(f"**At current pricing, the pool stays solvent in {r['solvency_pct']:.0f}% of simulated months** "
             f"(scenario: {scenario}).")
    counts, edges = np.histogram(r["ending"], bins=20)
    hist = pd.DataFrame({"Ending balance (Rs thousand)": [f"{(edges[i] + edges[i + 1]) / 2 / 1000:,.0f}" for i in range(len(counts))],
                         "Months": counts}).set_index("Ending balance (Rs thousand)")
    st.bar_chart(hist)
    st.caption("Months to the left of zero are insolvent: claims exceeded premiums plus reserve.")
    st.subheader("All scenarios side by side")
    comp = []
    for name, (a, b, cc) in SCENARIOS.items():
        x = run_stress_test(n_policies, days, claim_prob, avg_claim, avg_prem, reserve, a, b, cc)
        comp.append({"Scenario": name, "Solvent months": f"{x['solvency_pct']:.1f}%",
                     "Avg loss ratio": f"{x['avg_loss_ratio'] * 100:.0f}%", "Worst 5% balance": rs(x["p5_ending"])})
    st.dataframe(pd.DataFrame(comp), hide_index=True)


def admin_data():
    with get_db() as conn:
        today = get_sim_date(conn)
    st.subheader("Simulated clock")
    st.write(f"Current simulated date: **{d2s(today)}**. Advancing the clock earns premium, uses up cover days "
             "and builds Safe Days streaks for covered customers.")
    b = st.columns(3)
    if b[0].button("Advance 1 day"):
        advance_days(1)
        st.rerun()
    if b[1].button("Advance 7 days"):
        advance_days(7)
        st.rerun()
    if b[2].button("Advance 30 days"):
        advance_days(30)
        st.rerun()
    st.subheader("Demo data")
    if st.button("Load demo data (empty database only)"):
        report(*seed_demo_data())
        st.rerun()
    st.subheader("Reset")
    if st.checkbox("I understand this deletes all data") and st.button("Reset database"):
        reset_db()
        flash("success", "Database reset.")
        st.rerun()


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    st.set_page_config(page_title="DayCover", page_icon="🛡️", layout="wide")
    init_db()
    st.sidebar.title("DayCover")
    st.sidebar.caption("Pay-per-day micro insurance. Prototype with simulated data.")
    with get_db() as conn:
        st.sidebar.write(f"Simulated date: **{d2s(get_sim_date(conn))}**")
    role = st.sidebar.radio("I am a", ["Customer", "Admin"])
    show_flash()
    if role == "Customer":
        customer_portal()
    else:
        admin_portal()


if __name__ == "__main__":
    main()
