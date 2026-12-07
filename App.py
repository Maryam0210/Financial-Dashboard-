"""
InsureEase PK - Insurance Management System (PROTOTYPE)
=======================================================

A demo insurance platform that works like a traditional Pakistani insurer
(health, motor, life, takaful, travel, home, accident, crop) and also includes
the modern Pay-Per-Day micro-insurance idea.

Main features
  - Customer registration / login (CNIC, phone and email validation)
  - 9 insurance products with live premium quotes
  - Premium payment modes (annual, semi-annual, quarterly, monthly) and instalment schedule
  - Nominee details, policy certificate download, free-look cancellation, renewal
  - Claims with document checklist, waiting periods, co-pay/excess and sub-limits
  - Admin panel: claims approval, policies, customers, callback leads, loss ratio

NOTE: prototype only. Payments are simulated, tax/rates are demo values,
and data is stored in a local JSON file. Passwords are hashed, but this is not
production-grade security.

Run it:
    pip install -r requirements.txt
    streamlit run app.py
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import uuid
from collections import Counter
from datetime import date, datetime, time, timedelta
from pathlib import Path

import pandas as pd
import streamlit as st

# PDF certificates are optional; the app falls back to a .txt certificate.
try:
    from fpdf import FPDF

    PDF_AVAILABLE = True
except ImportError:  # pragma: no cover
    PDF_AVAILABLE = False


# --------------------------------------------------------------------------
# Configuration (all numbers are DEMO values - tweak freely)
# --------------------------------------------------------------------------
APP_NAME = "InsureEase PK"
CURRENCY = "PKR"
USD_TO_PKR = 280            # demo exchange rate for travel cover limits
TAX_PCT = 0.05              # demo tax / duty rate (real rates differ)
POLICY_FEE = 200            # one-time policy issuance fee
GRACE_DAYS = 30             # unpaid premium older than this makes a policy "Lapsed"
FREE_LOOK_DAYS = 15         # cancel within this many days for a refund (minus fee)
RENEWAL_WINDOW_DAYS = 30    # renewal opens this many days before expiry
RENEWAL_DISCOUNT = 0.05     # loyalty discount on renewal
REVIEW_THRESHOLD = 0.50     # claims above 50% of sum insured go to manual review
MIN_MICRO_PREMIUM = 50
DATA_FILE = Path("insurance_data.json")

ADMIN_EMAIL = "admin@insureease.pk"
ADMIN_PASSWORD = "admin123"

# name: (instalments per year, premium loading)
PAY_MODES = {
    "Annual": (1, 1.00),
    "Semi-annual": (2, 1.02),
    "Quarterly": (4, 1.04),
    "Monthly": (12, 1.06),
}
PAYMENT_METHODS = [
    "JazzCash (simulated)",
    "Easypaisa (simulated)",
    "Bank transfer (simulated)",
    "Debit/Credit card (simulated)",
]
CITIES = [
    "Lahore", "Karachi", "Islamabad", "Rawalpindi", "Faisalabad", "Multan",
    "Peshawar", "Quetta", "Hyderabad", "Sialkot", "Gujranwala", "Other",
]

CNIC_RE = re.compile(r"^\d{5}-\d{7}-\d$")
PHONE_RE = re.compile(r"^03\d{2}-?\d{7}$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

MICRO = "Pay-Per-Day Micro Insurance"
BASE_DOCS = ["Claim form", "CNIC copy", "Policy certificate"]
GENERAL_EXCLUDED = "Intentional or self-inflicted loss"


# --------------------------------------------------------------------------
# Product catalogue
# claims: claim type -> (extra documents, option the policy must include, max fraction of sum insured)
# --------------------------------------------------------------------------
PRODUCTS = {
    "Health Insurance": {
        "icon": "🏥",
        "about": "Hospitalisation cover for you and your family with a choice of annual limits.",
        "covers": ["Room and board", "Surgery and specialist fees", "ICU", "Pre/post hospitalisation", "Ambulance"],
        "exclusions": ["Cosmetic procedures", "Self-inflicted injury", "Illness in the first 30 days (waiting period)"],
        "pricing": "Plan base premium x age loading x family size, plus optional maternity (+20%) and OPD (+10%).",
        "claims": {
            "Hospitalisation": (["Discharge summary", "Original hospital bills"], None, 1.0),
            "Day-care procedure": (["Doctor's prescription", "Hospital bills"], None, 0.25),
            "Maternity": (["Doctor's certificate", "Hospital bills"], "Maternity cover", 0.15),
            "OPD consultation": (["Prescription", "Pharmacy and lab receipts"], "OPD cover", 0.02),
            "Accident emergency": (["Emergency / medico-legal report", "Hospital bills"], None, 1.0),
        },
        "waiting_days": 30, "waiting_exempt": ["Accident emergency"], "review_types": [],
        "installments": True, "loading": True, "charges": True, "nominee": False,
    },
    "Motor Insurance": {
        "icon": "🚗",
        "about": "Comprehensive or third-party cover for cars, motorcycles and commercial vehicles.",
        "covers": ["Accident damage", "Theft of vehicle", "Third-party injury and property damage",
                   "Optional riot, strike and terrorism cover"],
        "exclusions": ["Driving without a valid licence", "Drunk driving", "Wear and tear", "Racing"],
        "pricing": "Comprehensive: vehicle value x rate x age loading, less no-claim and tracker discounts. "
                   "Third party: flat premium by vehicle type.",
        "claims": {
            "Own damage (accident)": (["Repair estimate", "Photos of vehicle", "Driving licence", "Registration book"],
                                      "Comprehensive", 1.0),
            "Theft of vehicle": (["FIR / police report", "Registration book", "Both keys"], "Comprehensive", 1.0),
            "Riot / strike / terrorism damage": (["Repair estimate", "Photos of vehicle", "Police report"],
                                                 "Riot, strike & terrorism", 1.0),
            "Third-party liability": (["FIR / police report", "Third-party damage estimate", "Driving licence"],
                                      None, 1.0),
        },
        "waiting_days": 0, "waiting_exempt": [], "review_types": ["Theft of vehicle"],
        "installments": True, "loading": True, "charges": True, "nominee": False,
    },
    "Life Insurance (Term)": {
        "icon": "👨‍👩‍👧",
        "about": "Pays your family a lump sum if you pass away during the policy term.",
        "covers": ["Death benefit (sum assured)", "Optional accidental death rider"],
        "exclusions": ["Suicide in the first 2 years", "Death from war or criminal acts", "False information in the proposal"],
        "pricing": "Sum assured x age-band rate, +50% for smokers, plus optional accidental death rider.",
        "claims": {
            "Death claim (natural)": (["Death certificate (NADRA)", "Nominee CNIC", "Doctor / hospital report"], None, 1.0),
            "Accidental death (rider)": (["Death certificate (NADRA)", "FIR / post-mortem report", "Nominee CNIC"],
                                         "Accidental death rider", 1.0),
        },
        "waiting_days": 0, "waiting_exempt": [],
        "review_types": ["Death claim (natural)", "Accidental death (rider)"],
        "installments": True, "loading": True, "charges": True, "nominee": True,
    },
    "Family Takaful (Islamic)": {
        "icon": "🕌",
        "about": "Shariah-based protection and savings. Contributions go into a risk fund and an investment fund.",
        "covers": ["Death benefit", "Total permanent disability", "Investment fund value at maturity (illustrative)"],
        "exclusions": ["Suicide in the first 2 years", "Death from war or criminal acts"],
        "pricing": "Monthly contribution x 12, split into Wakalah fee (20%), Risk Fund (25%) and Investment Fund (55%). "
                   "Cover is a multiple of annual contribution based on age.",
        "claims": {
            "Death benefit": (["Death certificate (NADRA)", "Nominee CNIC"], None, 1.0),
            "Total permanent disability": (["Medical board report", "Hospital records"], None, 1.0),
        },
        "waiting_days": 0, "waiting_exempt": [], "review_types": ["Death benefit", "Total permanent disability"],
        "installments": True, "loading": False, "charges": False, "nominee": True, "default_mode": "Monthly",
    },
    "Travel Insurance": {
        "icon": "✈️",
        "about": "Medical and trip protection for Umrah/Hajj, Schengen and worldwide travel.",
        "covers": ["Emergency medical and hospitalisation abroad", "Baggage loss or delay", "Passport loss",
                   "Optional trip cancellation"],
        "exclusions": ["Pre-existing conditions", "Adventure sports (unless added)", "Travel against medical advice"],
        "pricing": "Daily rate by destination x days x travellers, +50% if senior (60+), +15% for trip cancellation.",
        "claims": {
            "Emergency medical (abroad)": (["Hospital bills", "Passport and visa copy", "Travel tickets"], None, 1.0),
            "Baggage loss or delay": (["Airline PIR report", "Passport and visa copy", "Purchase receipts"], None, 0.01),
            "Passport loss": (["Police report abroad", "Embassy letter"], None, 0.005),
            "Trip cancellation": (["Cancellation proof", "Tickets and receipts"], "Trip cancellation cover", 0.05),
        },
        "waiting_days": 0, "waiting_exempt": [], "review_types": [],
        "installments": False, "loading": False, "charges": True, "nominee": False,
    },
    "Home & Fire Insurance": {
        "icon": "🏠",
        "about": "Protects your house, apartment or shop and its contents against fire and other perils.",
        "covers": ["Fire and allied perils", "Optional theft / burglary", "Optional flood", "Optional earthquake"],
        "exclusions": ["War and nuclear risks", "Gradual deterioration", "Loss caused by the owner"],
        "pricing": "Building + contents value x peril rates x regional risk multiplier.",
        "claims": {
            "Fire damage": (["Fire brigade report", "Photos", "Repair / replacement estimate"], None, 1.0),
            "Theft / burglary": (["FIR / police report", "List of stolen items"], "Theft cover", 0.5),
            "Flood damage": (["Photos", "Damage assessment", "Repair estimate"], "Flood cover", 1.0),
            "Earthquake damage": (["Photos", "Engineer's report"], "Earthquake cover", 1.0),
        },
        "waiting_days": 0, "waiting_exempt": [], "review_types": [],
        "installments": True, "loading": True, "charges": True, "nominee": False,
    },
    "Personal Accident": {
        "icon": "🩹",
        "about": "Fixed benefit for accidental death, permanent disability and accident medical costs.",
        "covers": ["Accidental death", "Permanent disability", "Accident medical expenses (up to 10% of benefit)"],
        "exclusions": ["Illness", "Self-inflicted injury", "Hazardous sports"],
        "pricing": "Benefit amount x rate x occupation class factor, with a small loading above age 40.",
        "claims": {
            "Accidental death": (["Death certificate (NADRA)", "FIR / post-mortem report", "Nominee CNIC"], None, 1.0),
            "Permanent disability": (["Medical board report", "Hospital records"], None, 1.0),
            "Accident medical expenses": (["Hospital bills", "Accident report"], None, 0.10),
        },
        "waiting_days": 0, "waiting_exempt": [], "review_types": ["Accidental death", "Permanent disability"],
        "installments": True, "loading": True, "charges": True, "nominee": True,
    },
    "Crop Insurance": {
        "icon": "🌾",
        "about": "Seasonal protection for farmers against weather and pest losses.",
        "covers": ["Flood", "Hailstorm", "Pests and disease", "Optional drought"],
        "exclusions": ["Poor farming practice", "Theft of crop", "Losses outside the insured acreage"],
        "pricing": "Acres x insured value per acre x 3% (+1% for drought cover). Season cover of about 6 months.",
        "claims": {
            "Flood loss": (["Fard / land record", "Surveyor's loss report", "Photos of field"], None, 1.0),
            "Hailstorm loss": (["Fard / land record", "Surveyor's loss report", "Photos of field"], None, 1.0),
            "Pest / disease loss": (["Fard / land record", "Agriculture officer report", "Photos of field"], None, 1.0),
            "Drought loss": (["Fard / land record", "Surveyor's loss report", "Photos of field"], "Drought cover", 1.0),
        },
        "waiting_days": 0, "waiting_exempt": [], "review_types": [],
        "installments": False, "loading": False, "charges": True, "nominee": False,
    },
    MICRO: {
        "icon": "📱",
        "about": "Cover a phone, laptop, bike or baggage only for the days you need it.",
        "covers": ["Theft", "Accidental damage", "Other category-specific events"],
        "exclusions": ["Normal wear and tear", "Intentional damage", "Incidents in the first 2 hours after purchase"],
        "pricing": "Item value x category rate x risk multiplier x days, with 5/10/15% discount for 7/14/30+ days.",
        "claims": {},   # built from the category, see claim_catalog()
        "waiting_days": 0, "waiting_exempt": [], "review_types": [],
        "installments": False, "loading": False, "charges": False, "nominee": False,
    },
}

HEALTH_PLANS = {
    "Silver": {"limit": 300_000, "base": 6_000, "copay": 0.20},
    "Gold": {"limit": 750_000, "base": 12_000, "copay": 0.10},
    "Platinum": {"limit": 1_500_000, "base": 22_000, "copay": 0.0},
}
MOTOR_RATES = {"Car": (0.025, 2_500), "Motorcycle": (0.020, 700), "Commercial vehicle": (0.035, 4_500)}
NCB_DISCOUNT = {0: 0.0, 1: 0.10, 2: 0.15, 3: 0.20}
LIFE_RATES = [(30, 0.0015), (40, 0.0022), (50, 0.0045), (60, 0.0090), (65, 0.0160)]
TAKAFUL_SPLIT = [
    ("Wakalah (operator fee)", 0.20),
    ("Participant Risk Fund (Tabarru)", 0.25),
    ("Participant Investment Fund", 0.55),
]
TRAVEL_PLANS = {   # plan: (PKR per person per day, medical limit in USD)
    "Umrah / Hajj (Saudi Arabia)": (300, 20_000),
    "Asia": (500, 50_000),
    "Europe / Schengen": (900, 40_000),
    "Worldwide excluding USA/Canada": (1_300, 100_000),
    "Worldwide including USA/Canada": (2_200, 100_000),
}
REGION_RISK = {"Low risk area": 0.9, "Medium risk area": 1.0, "High risk area (flood / seismic)": 1.3}
PA_PLANS = {"Basic": 1_000_000, "Standard": 2_500_000, "Premium": 5_000_000}
OCCUPATION_CLASS = {
    "Class 1 - office / professional": 1.0,
    "Class 2 - driver / field work": 1.5,
    "Class 3 - labour / heavy work": 2.5,
}
CROPS = {"Wheat": 80_000, "Rice": 90_000, "Cotton": 100_000, "Sugarcane": 150_000, "Maize": 85_000}
MICRO_CATEGORIES = {
    "Phone": {"rate": 0.0015, "max_value": 300_000, "covered": ["Theft", "Accidental damage", "Screen break"]},
    "Laptop": {"rate": 0.0012, "max_value": 500_000, "covered": ["Theft", "Accidental damage", "Liquid damage"]},
    "Bike": {"rate": 0.0020, "max_value": 400_000, "covered": ["Theft", "Accident damage"]},
    "Camera": {"rate": 0.0014, "max_value": 400_000, "covered": ["Theft", "Accidental damage", "Liquid damage"]},
    "Travel baggage": {"rate": 0.0005, "max_value": 200_000, "covered": ["Theft", "Loss by carrier", "Damage in transit"]},
}
RISK_LEVELS = {
    "Normal (home city, everyday use)": 1.0,
    "Higher (crowded areas, events)": 1.3,
    "Travel abroad": 1.6,
}


# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------
def money(x: float, dp: int = 0) -> str:
    return f"{CURRENCY} {x:,.{dp}f}"


def uid(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:8].upper()}"


def hash_pw(password: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 100_000).hex()


def make_user(name, cnic, phone, email, city, password, role="customer") -> dict:
    salt = secrets.token_hex(8)
    return {
        "id": uid("USR"), "name": name, "cnic": cnic, "phone": phone, "email": email.lower(),
        "city": city, "role": role, "salt": salt, "pw_hash": hash_pw(password, salt),
        "created": date.today().isoformat(),
    }


# --------------------------------------------------------------------------
# Storage (JSON file, reloaded on every run so several browser tabs stay in sync)
# --------------------------------------------------------------------------
def save_store(store: dict) -> None:
    try:
        DATA_FILE.write_text(json.dumps(store, indent=2), encoding="utf-8")
    except OSError:
        st.warning("Could not save to disk (read-only folder?). Changes may be lost on refresh.")


def load_store() -> dict:
    store = {"users": [], "policies": [], "claims": [], "leads": []}
    if DATA_FILE.exists():
        try:
            store.update(json.loads(DATA_FILE.read_text(encoding="utf-8")))
        except (json.JSONDecodeError, OSError):
            pass
    if not any(u["role"] == "admin" for u in store["users"]):
        store["users"].append(
            make_user("Admin", "00000-0000000-0", "0300-0000000", ADMIN_EMAIL, "Lahore", ADMIN_PASSWORD, "admin")
        )
        save_store(store)
    return store


def get_store() -> dict:
    return st.session_state.store


def current_user() -> dict | None:
    uid_ = st.session_state.get("user_id")
    return next((u for u in get_store()["users"] if u["id"] == uid_), None)


def my_policies(user: dict) -> list[dict]:
    return [p for p in get_store()["policies"] if p["user_id"] == user["id"]]


def my_claims(user: dict) -> list[dict]:
    return [c for c in get_store()["claims"] if c["user_id"] == user["id"]]


def user_name(user_id: str) -> str:
    return next((u["name"] for u in get_store()["users"] if u["id"] == user_id), "Unknown")


# --------------------------------------------------------------------------
# Premium calculation (pure functions, easy to test)
# --------------------------------------------------------------------------
def make_quote(net, sum_insured, term_days=365, options=None, excess_pct=0.0, excess_fixed=0,
               details=None, breakdown=None, blockers=None, notes=None, waiting_hours=0, category=None) -> dict:
    """net = premium per policy year (or for the whole term if shorter than a year)."""
    return {
        "net": float(net), "sum_insured": float(sum_insured), "term_days": int(term_days),
        "options": options or [], "excess_pct": excess_pct, "excess_fixed": excess_fixed,
        "details": details or {}, "breakdown": breakdown or [], "blockers": blockers or [],
        "notes": notes or [], "waiting_hours": waiting_hours, "category": category,
    }


def calc_health(plan, age, spouse, kids, maternity, opd) -> dict:
    cfg = HEALTH_PLANS[plan]
    age_factor = 1 + max(0, age - 30) * 0.02
    members = 1 + (0.8 if spouse else 0) + 0.5 * kids
    base = cfg["base"] * age_factor * members
    extras = (0.20 if maternity else 0) + (0.10 if opd else 0)
    options = [o for o, on in (("Maternity cover", maternity), ("OPD cover", opd)) if on]
    return make_quote(
        net=base * (1 + extras), sum_insured=cfg["limit"], options=options, excess_pct=cfg["copay"],
        details={"Plan": plan, "Eldest member age": age, "Spouse covered": "Yes" if spouse else "No",
                 "Children covered": kids},
        breakdown=[("Plan base premium", cfg["base"]), ("Age and family-size loading", base - cfg["base"]),
                   ("Optional covers", base * extras)],
        notes=["Illness claims have a 30-day waiting period. Accidents are covered from day one."],
    )


def calc_motor(vtype, reg_no, value, vage, cover, tracker, rst, ncb_years) -> dict:
    rate, tp_flat = MOTOR_RATES[vtype]
    blockers = [] if reg_no.strip() else ["Enter the vehicle registration number."]
    details = {"Vehicle type": vtype, "Registration no.": reg_no.strip().upper(), "Vehicle value": money(value),
               "Vehicle age (years)": vage, "Cover type": cover}
    if cover == "Third party only":
        return make_quote(net=tp_flat, sum_insured=1_000_000, details=details,
                          breakdown=[("Third-party premium (flat)", tp_flat)], blockers=blockers,
                          notes=["Third-party cover pays for injury or damage you cause to others (limit PKR 1,000,000)."])
    base = value * rate
    age_load = base * 0.02 * min(vage, 15)
    subtotal = base + age_load
    ncb = -subtotal * NCB_DISCOUNT[ncb_years]
    trk = -subtotal * 0.10 if tracker else 0
    rst_c = base * 0.10 if rst else 0
    options = ["Comprehensive"] + (["Riot, strike & terrorism"] if rst else [])
    details["Tracker installed"] = "Yes" if tracker else "No"
    details["No-claim years"] = ncb_years
    return make_quote(
        net=subtotal + ncb + trk + rst_c, sum_insured=value, options=options, excess_fixed=5_000, details=details,
        breakdown=[("Base premium", base), ("Vehicle age loading", age_load), ("No-claim discount", ncb),
                   ("Tracker discount", trk), ("Riot, strike & terrorism", rst_c)],
        blockers=blockers, notes=["A fixed excess of PKR 5,000 applies to every own-damage claim."],
    )


def life_rate(age: int) -> float:
    for limit, rate in LIFE_RATES:
        if age <= limit:
            return rate
    return LIFE_RATES[-1][1]


def calc_life(age, sum_assured, years, smoker, rider) -> dict:
    blockers = ["Age plus policy term cannot exceed 70 years."] if age + years > 70 else []
    base = sum_assured * life_rate(age)
    smoke = base * 0.5 if smoker else 0
    rider_c = sum_assured * 0.0004 if rider else 0
    return make_quote(
        net=base + smoke + rider_c, sum_insured=sum_assured, term_days=years * 365,
        options=["Accidental death rider"] if rider else [],
        details={"Age at entry": age, "Policy term (years)": years, "Smoker": "Yes" if smoker else "No"},
        breakdown=[("Base premium", base), ("Smoker loading", smoke), ("Accidental death rider", rider_c)],
        blockers=blockers, notes=["Premium is due every policy year for the whole term."],
    )


def takaful_multiple(age: int) -> int:
    return 20 if age <= 40 else 15 if age <= 50 else 10


def takaful_fund_value(monthly: float, years: int, annual_return: float = 0.07) -> float:
    pif_monthly = monthly * dict(TAKAFUL_SPLIT)["Participant Investment Fund"]
    r, n = annual_return / 12, years * 12
    return pif_monthly * (((1 + r) ** n - 1) / r)


def calc_takaful(age, monthly, years) -> dict:
    annual = monthly * 12
    blockers = ["Age plus plan term cannot exceed 70 years."] if age + years > 70 else []
    fund = takaful_fund_value(monthly, years)
    return make_quote(
        net=annual, sum_insured=annual * takaful_multiple(age), term_days=years * 365,
        details={"Age at entry": age, "Monthly contribution": money(monthly), "Plan term (years)": years},
        breakdown=[(label, annual * pct) for label, pct in TAKAFUL_SPLIT], blockers=blockers,
        notes=[f"Illustrative investment fund at maturity (7% a year, NOT guaranteed): {money(fund)}.",
               "Takaful is based on mutual guarantee (tabarru). Surplus in the risk fund may be shared with participants."],
    )


def calc_travel(plan, travelers, senior, days, cancel) -> dict:
    daily, usd_limit = TRAVEL_PLANS[plan]
    base = daily * days * travelers
    senior_c = base * 0.5 if senior else 0
    cancel_c = base * 0.15 if cancel else 0
    return make_quote(
        net=base + senior_c + cancel_c, sum_insured=usd_limit * USD_TO_PKR, term_days=days,
        options=["Trip cancellation cover"] if cancel else [], excess_fixed=5_000,
        details={"Destination plan": plan, "Travellers": travelers, "Trip length (days)": days,
                 "Medical limit": f"USD {usd_limit:,}"},
        breakdown=[("Base premium", base), ("Senior traveller loading", senior_c), ("Trip cancellation", cancel_c)],
        notes=[f"Medical limit USD {usd_limit:,} converted at a demo rate of {USD_TO_PKR} PKR per USD."],
    )


def calc_home(ptype, address, building, contents, theft, flood, quake, region) -> dict:
    mult = REGION_RISK[region]
    total = building + contents
    fire = total * 0.0010 * mult
    theft_c = contents * 0.0015 * mult if theft else 0
    flood_c = total * 0.0008 * mult if flood else 0
    quake_c = total * 0.0007 * mult if quake else 0
    options = ["Fire & allied perils"] + [o for o, on in (("Theft cover", theft), ("Flood cover", flood),
                                                         ("Earthquake cover", quake)) if on]
    return make_quote(
        net=fire + theft_c + flood_c + quake_c, sum_insured=total, options=options, excess_pct=0.05,
        details={"Property type": ptype, "Address": address.strip(), "Building value": money(building),
                 "Contents value": money(contents), "Region": region},
        breakdown=[("Fire and allied perils", fire), ("Theft / burglary", theft_c), ("Flood", flood_c),
                   ("Earthquake", quake_c)],
        blockers=[] if address.strip() else ["Enter the property address."],
        notes=["A 5% excess is deducted from every approved claim."],
    )


def calc_pa(plan, occupation, age) -> dict:
    benefit = PA_PLANS[plan]
    base = benefit * 0.002 * OCCUPATION_CLASS[occupation]
    age_load = base * 0.01 * max(0, age - 40)
    return make_quote(
        net=base + age_load, sum_insured=benefit,
        details={"Plan": plan, "Occupation": occupation, "Age": age, "Benefit amount": money(benefit)},
        breakdown=[("Base premium", base), ("Age loading", age_load)],
        blockers=["Maximum entry age is 65."] if age > 65 else [],
    )


def calc_crop(crop, acres, district, drought) -> dict:
    sum_insured = CROPS[crop] * acres
    return make_quote(
        net=sum_insured * (0.03 + (0.01 if drought else 0)), sum_insured=sum_insured, term_days=180,
        options=["Drought cover"] if drought else [], excess_pct=0.10,
        details={"Crop": crop, "Acres": acres, "District": district.strip(),
                 "Insured value per acre": money(CROPS[crop])},
        breakdown=[("Base premium (3%)", sum_insured * 0.03), ("Drought cover (1%)", sum_insured * 0.01 if drought else 0)],
        blockers=[] if district.strip() else ["Enter the district."],
        notes=["A 10% deductible applies to every approved crop claim. Season cover is about 6 months."],
    )


def micro_discount(days: int) -> float:
    return 0.15 if days >= 30 else 0.10 if days >= 14 else 0.05 if days >= 7 else 0.0


def calc_micro(category, item_name, value, days, risk_label, photo_name) -> dict:
    daily = value * MICRO_CATEGORIES[category]["rate"] * RISK_LEVELS[risk_label]
    subtotal = daily * days
    discount = subtotal * micro_discount(days)
    net = max(subtotal - discount, MIN_MICRO_PREMIUM)
    blockers = []
    if not item_name.strip():
        blockers.append("Enter the item name.")
    if not photo_name:
        blockers.append("Upload a photo of the item.")
    return make_quote(
        net=net, sum_insured=value, term_days=days, excess_pct=0.10, waiting_hours=2, category=category,
        details={"Category": category, "Item": item_name.strip(), "Item value": money(value),
                 "Days covered": days, "Photo on file": photo_name or "-"},
        breakdown=[(f"Daily premium {money(daily, 2)} x {days} days", subtotal), ("Long-stay discount", -discount),
                   ("Minimum premium top-up", max(0.0, net - (subtotal - discount)))],
        blockers=blockers,
        notes=["Cover starts 2 hours after purchase. A 10% deductible applies to approved claims."],
    )


def finalize(net: float, product: str, mode: str) -> dict:
    """Add payment-mode loading, tax and fee, and work out the instalment amount."""
    cfg = PRODUCTS[product]
    n = PAY_MODES[mode][0] if cfg["installments"] else 1
    loading = PAY_MODES[mode][1] if (cfg["installments"] and cfg["loading"]) else 1.0
    subtotal = net * loading
    tax = subtotal * TAX_PCT if cfg["charges"] else 0.0
    fee = POLICY_FEE if cfg["charges"] else 0
    return {
        "n": n, "subtotal": round(subtotal, 2), "tax": round(tax, 2), "fee": fee,
        "installment": round((subtotal + tax) / n, 2),
        "first_year_total": round(subtotal + tax + fee, 2),
    }


def build_schedule(start: date, n: int, years: int, installment: float, fee: float) -> list[dict]:
    rows = []
    for i in range(n * years):
        due = start + timedelta(days=round(i * 365 / n))
        rows.append({"no": i + 1, "due": due.isoformat(), "amount": round(installment + (fee if i == 0 else 0), 2),
                     "paid_on": None, "receipt": None, "method": None})
    return rows


def pay_installment(inst: dict, method: str) -> None:
    inst["paid_on"] = date.today().isoformat()
    inst["receipt"] = uid("RCPT")
    inst["method"] = method


# --------------------------------------------------------------------------
# Policy lifecycle
# --------------------------------------------------------------------------
def create_policy(user, product, res, start, mode, method, nominee, renewal_of=None) -> dict:
    fin = finalize(res["net"], product, mode)
    years = max(1, round(res["term_days"] / 365))
    schedule = build_schedule(start, fin["n"], years, fin["installment"], fin["fee"])
    pay_installment(schedule[0], method)
    return {
        "id": uid("POL"), "user_id": user["id"], "holder": {"name": user["name"], "cnic": user["cnic"]},
        "product": product, "category": res.get("category"), "details": res["details"],
        "options": res["options"], "sum_insured": res["sum_insured"], "net_annual": res["net"],
        "breakdown": res["breakdown"], "term_days": res["term_days"],
        "start_date": start.isoformat(),
        "end_date": (start + timedelta(days=res["term_days"] - 1)).isoformat(),
        "pay_mode": mode, "installments": schedule, "excess_pct": res["excess_pct"],
        "excess_fixed": res["excess_fixed"], "waiting_hours": res.get("waiting_hours", 0),
        "nominee": nominee, "purchased_at": datetime.now().isoformat(timespec="seconds"),
        "renewal_of": renewal_of, "cancelled": False, "refund": 0.0,
    }


def res_from_policy(p: dict) -> dict:
    return make_quote(
        net=p["net_annual"], sum_insured=p["sum_insured"], term_days=p["term_days"], options=list(p["options"]),
        excess_pct=p["excess_pct"], excess_fixed=p["excess_fixed"], details=dict(p["details"]),
        breakdown=[list(b) for b in p["breakdown"]], waiting_hours=p["waiting_hours"], category=p.get("category"),
    )


def coverage_window(p: dict) -> tuple[datetime, datetime]:
    start_day = datetime.combine(date.fromisoformat(p["start_date"]), time.min)
    purchased = datetime.fromisoformat(p["purchased_at"])
    start = max(start_day, purchased + timedelta(hours=p["waiting_hours"]))
    end = datetime.combine(date.fromisoformat(p["end_date"]), time.max)
    return start, end


def is_lapsed(p: dict, now: datetime) -> bool:
    limit = now.date() - timedelta(days=GRACE_DAYS)
    return any(not i["paid_on"] and date.fromisoformat(i["due"]) < limit for i in p["installments"])


def policy_status(p: dict, now: datetime | None = None) -> str:
    now = now or datetime.now()
    if p.get("cancelled"):
        return "Cancelled"
    start, end = coverage_window(p)
    if now > end:
        return "Expired"
    if is_lapsed(p, now):
        return "Lapsed"
    if now < start:
        return "Upcoming"
    return "Active"


def next_due(p: dict) -> dict | None:
    return next((i for i in p["installments"] if not i["paid_on"]), None)


def paid_total(p: dict) -> float:
    return sum(i["amount"] for i in p["installments"] if i["paid_on"])


def renewal_due(p: dict, store: dict) -> bool:
    if p.get("cancelled") or any(x.get("renewal_of") == p["id"] for x in store["policies"]):
        return False
    end = date.fromisoformat(p["end_date"])
    return date.today() >= end - timedelta(days=RENEWAL_WINDOW_DAYS) and date.today() <= end + timedelta(days=30)


def free_look_ok(p: dict, store: dict) -> bool:
    purchased = datetime.fromisoformat(p["purchased_at"]).date()
    has_claim = any(c["policy_id"] == p["id"] for c in store["claims"])
    return (PRODUCTS[p["product"]]["charges"] and not p.get("cancelled") and not has_claim
            and date.today() <= purchased + timedelta(days=FREE_LOOK_DAYS))


# --------------------------------------------------------------------------
# Claims engine
# --------------------------------------------------------------------------
def claim_catalog(policy: dict) -> dict:
    if policy["product"] == MICRO:
        covered = MICRO_CATEGORIES[policy["category"]]["covered"]
        return {c: (["Photos of the item"] + (["Police report (FIR)"] if c == "Theft" else []), None, 1.0)
                for c in covered}
    return PRODUCTS[policy["product"]]["claims"]


def required_documents(policy: dict, ctype: str) -> list[str]:
    extra = claim_catalog(policy).get(ctype, ([], None, 1.0))[0]
    return BASE_DOCS + list(extra)


def evaluate_claim(policy, ctype, incident_dt, amount, previous, now=None) -> tuple[str, float, str]:
    """Rule-based decision. Returns (status, provisional payout, reason)."""
    now = now or datetime.now()
    prod = PRODUCTS[policy["product"]]
    catalog = claim_catalog(policy)

    if ctype not in catalog:
        return "Rejected", 0.0, "Intentional or self-inflicted loss is excluded under every policy."
    _docs, needs, limit_frac = catalog[ctype]

    status = policy_status(policy, now)
    if status == "Cancelled":
        return "Rejected", 0.0, "The policy was cancelled."
    if status == "Lapsed":
        return "Rejected", 0.0, "The policy has lapsed because a premium is overdue. Pay the overdue premium first."

    start, end = coverage_window(policy)
    if incident_dt < start:
        purchased = datetime.fromisoformat(policy["purchased_at"])
        if policy["waiting_hours"] and incident_dt < purchased + timedelta(hours=policy["waiting_hours"]):
            return "Rejected", 0.0, f"Incident happened inside the {policy['waiting_hours']}-hour waiting period."
        return "Rejected", 0.0, "Incident happened before the cover started."
    if incident_dt > end:
        return "Rejected", 0.0, "Incident happened after the cover ended."

    wait = prod.get("waiting_days", 0)
    if wait and ctype not in prod.get("waiting_exempt", []) and incident_dt < start + timedelta(days=wait):
        return "Rejected", 0.0, f"Illness claims are not payable during the {wait}-day waiting period."

    if needs and needs not in policy["options"]:
        return "Rejected", 0.0, f"Your policy does not include '{needs}'."
    if amount <= 0:
        return "Rejected", 0.0, "Claim amount must be greater than zero."

    remaining = policy["sum_insured"] - previous
    if remaining <= 0:
        return "Rejected", 0.0, "The sum insured has already been fully paid out."

    claimable = min(amount, remaining, policy["sum_insured"] * limit_frac)
    payout = round(max(0.0, claimable - claimable * policy["excess_pct"] - policy["excess_fixed"]), 2)
    if payout <= 0:
        return "Rejected", 0.0, "The claim amount is within the policy excess / co-pay, so nothing is payable."

    if ctype in prod.get("review_types", []) or claimable > policy["sum_insured"] * REVIEW_THRESHOLD:
        return "Under review", payout, "Sent to a claims officer for review (provisional payout shown)."
    return "Approved", payout, "Approved automatically after the policy excess / co-pay."


# --------------------------------------------------------------------------
# Policy document (PDF or text)
# --------------------------------------------------------------------------
def latin(text) -> str:
    return str(text).encode("latin-1", "replace").decode("latin-1")


def build_document(p: dict) -> tuple[bytes, str, str]:
    start, end = coverage_window(p)
    cfg = PRODUCTS[p["product"]]
    details = [f"{k}: {v}" for k, v in p["details"].items()]
    summary = [
        f"Policy ID: {p['id']}", f"Product: {p['product']}",
        f"Policy holder: {p['holder']['name']} (CNIC {p['holder']['cnic']})",
        f"Sum insured: {money(p['sum_insured'])}",
        f"Cover period: {start:%d %b %Y %H:%M} to {end:%d %b %Y %H:%M}",
        f"Premium payment: {p['pay_mode']}, paid so far {money(paid_total(p), 2)}",
        f"Excess / co-pay: {int(p['excess_pct'] * 100)}% + {money(p['excess_fixed'])}",
    ]
    if p.get("nominee"):
        n = p["nominee"]
        summary.append(f"Nominee: {n['name']} ({n['relationship']}), CNIC {n['cnic']}")
    sections = [
        ("Policy summary", summary), ("Insured details", details),
        ("What is covered", [f"- {c}" for c in cfg["covers"]]),
        ("Main exclusions", [f"- {c}" for c in cfg["exclusions"]]),
        ("Important", ["PROTOTYPE DEMO ONLY - this is not a real insurance policy."]),
    ]
    if PDF_AVAILABLE:
        pdf = FPDF()
        pdf.add_page()
        pdf.set_font("Helvetica", "B", 16)
        pdf.cell(0, 10, latin(f"{APP_NAME} - Policy Schedule"), new_x="LMARGIN", new_y="NEXT", align="C")
        pdf.ln(4)
        for title, lines in sections:
            pdf.set_font("Helvetica", "B", 12)
            pdf.cell(0, 8, latin(title), new_x="LMARGIN", new_y="NEXT")
            pdf.set_font("Helvetica", "", 10)
            for line in lines:
                pdf.multi_cell(0, 6, latin(line), new_x="LMARGIN", new_y="NEXT")
            pdf.ln(2)
        return bytes(pdf.output()), f"policy_{p['id']}.pdf", "application/pdf"
    text = f"{APP_NAME} - POLICY SCHEDULE\n\n" + "\n\n".join(f"{t}\n" + "\n".join(ls) for t, ls in sections)
    return text.encode("utf-8"), f"policy_{p['id']}.txt", "text/plain"


# --------------------------------------------------------------------------
# Quote forms (widgets) - one per product
# --------------------------------------------------------------------------
def quote_health() -> dict:
    plan = st.selectbox(
        "Plan", list(HEALTH_PLANS),
        format_func=lambda p: f"{p} (limit {money(HEALTH_PLANS[p]['limit'])}, co-pay {int(HEALTH_PLANS[p]['copay'] * 100)}%)")
    c1, c2 = st.columns(2)
    age = c1.number_input("Age of eldest member", 18, 70, 35)
    spouse = c1.checkbox("Include spouse")
    kids = c2.number_input("Number of children (max 5)", 0, 5, 0)
    maternity = c2.checkbox("Add maternity cover (+20%)")
    opd = c2.checkbox("Add OPD cover (+10%)")
    return calc_health(plan, int(age), spouse, int(kids), maternity, opd)


def quote_motor() -> dict:
    vtype = st.selectbox("Vehicle type", list(MOTOR_RATES))
    c1, c2 = st.columns(2)
    reg = c1.text_input("Registration number", placeholder="e.g. LEA-1234")
    value = c1.number_input("Vehicle value (PKR)", 50_000, 50_000_000, 2_000_000, step=50_000)
    vage = c2.number_input("Vehicle age (years)", 0, 25, 3)
    cover = c2.radio("Cover type", ["Comprehensive", "Third party only"])
    tracker = rst = False
    ncb = 0
    if cover == "Comprehensive":
        tracker = c1.checkbox("Tracker installed (-10%)")
        rst = c2.checkbox("Add riot, strike & terrorism cover")
        ncb = c1.selectbox("No-claim years", [0, 1, 2, 3], format_func=lambda y: f"{y} year(s)")
    return calc_motor(vtype, reg, int(value), int(vage), cover, tracker, rst, ncb)


def quote_life() -> dict:
    c1, c2 = st.columns(2)
    age = c1.number_input("Your age", 18, 65, 30)
    smoker = c1.checkbox("Smoker")
    sum_assured = c2.number_input("Sum assured (PKR)", 1_000_000, 50_000_000, 5_000_000, step=500_000)
    years = c2.slider("Policy term (years)", 5, 30, 20)
    rider = st.checkbox("Add accidental death rider")
    return calc_life(int(age), int(sum_assured), int(years), smoker, rider)


def quote_takaful() -> dict:
    c1, c2 = st.columns(2)
    age = c1.number_input("Your age", 18, 60, 30)
    monthly = c2.number_input("Monthly contribution (PKR)", 2_000, 100_000, 5_000, step=500)
    years = st.selectbox("Plan term (years)", [10, 15, 20, 25], index=2)
    return calc_takaful(int(age), int(monthly), int(years))


def quote_travel() -> dict:
    plan = st.selectbox("Destination plan", list(TRAVEL_PLANS))
    c1, c2 = st.columns(2)
    travelers = c1.number_input("Number of travellers", 1, 10, 1)
    days = c1.number_input("Trip length (days)", 1, 180, 14)
    senior = c2.checkbox("A traveller is 60 or older (+50%)")
    cancel = c2.checkbox("Add trip cancellation cover (+15%)")
    return calc_travel(plan, int(travelers), senior, int(days), cancel)


def quote_home() -> dict:
    c1, c2 = st.columns(2)
    ptype = c1.selectbox("Property type", ["House", "Apartment", "Shop / Office"])
    address = c1.text_input("Property address")
    building = c1.number_input("Building value (PKR)", 500_000, 200_000_000, 10_000_000, step=100_000)
    contents = c2.number_input("Contents value (PKR)", 0, 20_000_000, 1_000_000, step=50_000)
    region = c2.selectbox("Area risk", list(REGION_RISK))
    st.caption("Fire and allied perils are always included. Add more perils below:")
    p1, p2, p3 = st.columns(3)
    theft = p1.checkbox("Theft / burglary")
    flood = p2.checkbox("Flood")
    quake = p3.checkbox("Earthquake")
    return calc_home(ptype, address, int(building), int(contents), theft, flood, quake, region)


def quote_pa() -> dict:
    c1, c2 = st.columns(2)
    plan = c1.selectbox("Plan", list(PA_PLANS), format_func=lambda p: f"{p} (benefit {money(PA_PLANS[p])})")
    occupation = c2.selectbox("Occupation class", list(OCCUPATION_CLASS))
    age = c1.number_input("Age", 18, 75, 30)
    return calc_pa(plan, occupation, int(age))


def quote_crop() -> dict:
    c1, c2 = st.columns(2)
    crop = c1.selectbox("Crop", list(CROPS), format_func=lambda c: f"{c} (insured {money(CROPS[c])} per acre)")
    acres = c1.number_input("Land under crop (acres)", 1, 500, 10)
    district = c2.text_input("District")
    drought = c2.checkbox("Add drought cover (+1%)")
    return calc_crop(crop, int(acres), district, drought)


def quote_micro() -> dict:
    category = st.selectbox("What do you want to cover?", list(MICRO_CATEGORIES))
    cfg = MICRO_CATEGORIES[category]
    c1, c2 = st.columns(2)
    item = c1.text_input("Item name / model", placeholder="e.g. Samsung S23")
    value = c1.number_input(f"Item value ({CURRENCY})", 1_000, cfg["max_value"], min(50_000, cfg["max_value"]), step=1_000)
    days = c2.number_input("Days of cover", 1, 90, 3)
    risk = c2.selectbox("Where will you use it?", list(RISK_LEVELS))
    photo = st.file_uploader("Photo of the item (proof of condition)", type=["jpg", "jpeg", "png"])
    return calc_micro(category, item, int(value), int(days), risk, photo.name if photo else "")


QUOTERS = {
    "Health Insurance": quote_health, "Motor Insurance": quote_motor, "Life Insurance (Term)": quote_life,
    "Family Takaful (Islamic)": quote_takaful, "Travel Insurance": quote_travel,
    "Home & Fire Insurance": quote_home, "Personal Accident": quote_pa, "Crop Insurance": quote_crop,
    MICRO: quote_micro,
}


def ask_nominee() -> tuple[dict, list[str]]:
    c1, c2, c3 = st.columns(3)
    name = c1.text_input("Nominee name")
    cnic = c2.text_input("Nominee CNIC", placeholder="12345-1234567-1")
    rel = c3.selectbox("Relationship", ["Spouse", "Son / Daughter", "Parent", "Sibling", "Other"])
    blockers = []
    if not name.strip():
        blockers.append("Enter the nominee's name.")
    if not CNIC_RE.match(cnic.strip()):
        blockers.append("Enter the nominee's CNIC as 12345-1234567-1.")
    return {"name": name.strip(), "cnic": cnic.strip(), "relationship": rel}, blockers


def show_quote(res: dict, fin: dict) -> None:
    c1, c2, c3 = st.columns(3)
    c1.metric("Sum insured", money(res["sum_insured"]))
    c2.metric("Each instalment" if fin["n"] > 1 else "Premium", money(fin["installment"], 2))
    c3.metric("Pay today", money(fin["installment"] + fin["fee"], 2))
    rows = [(label, amt) for label, amt in res["breakdown"] if abs(amt) > 0.005]
    loading = fin["subtotal"] - res["net"]
    if abs(loading) > 0.005:
        rows.append(("Instalment loading", loading))
    if fin["tax"]:
        rows.append(("Tax / duty (demo rate)", fin["tax"]))
    if fin["fee"]:
        rows.append(("Policy fee (one time)", fin["fee"]))
    rows.append(("Total for the first policy year", fin["first_year_total"]))
    st.dataframe(pd.DataFrame({"Component": [r[0] for r in rows],
                               f"Amount ({CURRENCY})": [f"{r[1]:,.2f}" for r in rows]}), hide_index=True)
    for note in res["notes"]:
        st.caption(note)


# --------------------------------------------------------------------------
# Pages - public
# --------------------------------------------------------------------------
def page_home(user) -> None:
    st.header("Insurance made simple")
    st.write("Buy, pay, renew and claim - all in one place. Register to get a quote and buy a policy.")
    cols = st.columns(3)
    for i, (name, cfg) in enumerate(PRODUCTS.items()):
        with cols[i % 3]:
            st.markdown(f"### {cfg['icon']} {name}")
            st.caption(cfg["about"])
    st.info("Open **Login / Register** in the menu to get started.")


def page_products(user) -> None:
    st.header("Our Insurance Products")
    for name, cfg in PRODUCTS.items():
        with st.expander(f"{cfg['icon']} {name}"):
            st.write(cfg["about"])
            st.markdown("**What is covered**\n" + "\n".join(f"- {c}" for c in cfg["covers"]))
            st.markdown("**Main exclusions**\n" + "\n".join(f"- {c}" for c in cfg["exclusions"]))
            st.markdown(f"**How the premium is calculated:** {cfg['pricing']}")


def page_contact(user) -> None:
    st.header("Contact Us / Request a Callback")
    store = get_store()
    st.write("Leave your details and an insurance advisor will call you back.")
    name = st.text_input("Your name", value=user["name"] if user else "")
    phone = st.text_input("Phone", value=user["phone"] if user else "", placeholder="0300-1234567")
    c1, c2 = st.columns(2)
    city = c1.selectbox("City", CITIES, index=CITIES.index(user["city"]) if user and user["city"] in CITIES else 0)
    interest = c2.selectbox("Interested in", list(PRODUCTS))
    slot = st.selectbox("Best time to call", ["Morning", "Afternoon", "Evening"])
    if st.button("Request callback", type="primary"):
        if not name.strip() or not PHONE_RE.match(phone.strip()):
            st.error("Enter your name and a valid mobile number (03XX-XXXXXXX).")
        else:
            store["leads"].append({"id": uid("LEAD"), "name": name.strip(), "phone": phone.strip(), "city": city,
                                   "interest": interest, "slot": slot, "created": datetime.now().strftime("%Y-%m-%d %H:%M")})
            save_store(store)
            st.success("Thank you! An advisor will contact you soon.")


def page_auth(user) -> None:
    st.header("Login / Register")
    store = get_store()
    tab_login, tab_reg = st.tabs(["Login", "Create account"])
    with tab_login:
        email = st.text_input("Email", key="login_email")
        pw = st.text_input("Password", type="password", key="login_pw")
        if st.button("Login", type="primary"):
            u = next((x for x in store["users"] if x["email"] == email.strip().lower()), None)
            if u and hmac.compare_digest(hash_pw(pw, u["salt"]), u["pw_hash"]):
                st.session_state.user_id = u["id"]
                st.rerun()
            else:
                st.error("Wrong email or password.")
        st.caption(f"Demo admin login: {ADMIN_EMAIL} / {ADMIN_PASSWORD}")
    with tab_reg:
        name = st.text_input("Full name")
        c1, c2 = st.columns(2)
        cnic = c1.text_input("CNIC", placeholder="12345-1234567-1")
        phone = c2.text_input("Mobile", placeholder="0300-1234567")
        email = c1.text_input("Email", key="reg_email")
        city = c2.selectbox("City", CITIES)
        pw1 = c1.text_input("Password (min 6 characters)", type="password", key="reg_pw1")
        pw2 = c2.text_input("Confirm password", type="password", key="reg_pw2")
        if st.button("Create account", type="primary"):
            errors = []
            if not name.strip():
                errors.append("Enter your full name.")
            if not CNIC_RE.match(cnic.strip()):
                errors.append("CNIC must look like 12345-1234567-1.")
            if not PHONE_RE.match(phone.strip()):
                errors.append("Mobile must look like 0300-1234567.")
            if not EMAIL_RE.match(email.strip()):
                errors.append("Enter a valid email address.")
            if len(pw1) < 6 or pw1 != pw2:
                errors.append("Passwords must match and be at least 6 characters.")
            if any(u["email"] == email.strip().lower() or u["cnic"] == cnic.strip() for u in store["users"]):
                errors.append("An account with this email or CNIC already exists.")
            if errors:
                for e in errors:
                    st.error(e)
            else:
                new = make_user(name.strip(), cnic.strip(), phone.strip(), email.strip(), city, pw1)
                store["users"].append(new)
                save_store(store)
                st.session_state.user_id = new["id"]
                st.rerun()


# --------------------------------------------------------------------------
# Pages - customer
# --------------------------------------------------------------------------
def page_dashboard(user) -> None:
    st.header(f"Welcome, {user['name'].split()[0]}")
    store = get_store()
    policies, claims = my_policies(user), my_claims(user)
    active = [p for p in policies if policy_status(p) == "Active"]
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Active policies", len(active))
    c2.metric("Total cover", money(sum(p["sum_insured"] for p in active)))
    c3.metric("Premium paid", money(sum(paid_total(p) for p in policies), 2))
    c4.metric("Claims under review", sum(1 for c in claims if c["status"] == "Under review"))

    today = date.today()
    for p in policies:
        if p.get("cancelled"):
            continue
        due = next_due(p)
        if due and date.fromisoformat(due["due"]) < today:
            st.error(f"Premium overdue on {p['id']} ({p['product']}): {money(due['amount'], 2)} was due {due['due']}.")
        elif due and date.fromisoformat(due["due"]) <= today + timedelta(days=15):
            st.warning(f"Premium due soon on {p['id']}: {money(due['amount'], 2)} on {due['due']}.")
        if renewal_due(p, store):
            st.info(f"{p['id']} ({p['product']}) ends on {p['end_date']}. You can renew it in My Policies.")

    st.subheader("Your policies")
    if not policies:
        st.write("No policies yet. Open **Buy Insurance** to get your first cover.")
        return
    st.dataframe(pd.DataFrame([{
        "Policy": p["id"], "Product": p["product"], "Status": policy_status(p),
        "Sum insured": money(p["sum_insured"]), "Ends": p["end_date"],
    } for p in reversed(policies)]), hide_index=True)


def page_buy(user) -> None:
    st.header("Buy Insurance")
    store = get_store()
    product = st.selectbox("Choose a product", list(PRODUCTS), format_func=lambda p: f"{PRODUCTS[p]['icon']} {p}")
    cfg = PRODUCTS[product]
    st.caption(cfg["about"])
    with st.expander("What is covered and what is not"):
        st.markdown("**Covered**\n" + "\n".join(f"- {c}" for c in cfg["covers"]))
        st.markdown("**Exclusions**\n" + "\n".join(f"- {c}" for c in cfg["exclusions"]))

    start = st.date_input("Cover starts on", value=date.today(), min_value=date.today())
    st.subheader("Cover details")
    res = QUOTERS[product]()
    blockers = list(res["blockers"])

    nominee = None
    if cfg["nominee"]:
        st.subheader("Nominee (who receives the benefit)")
        nominee, nominee_blockers = ask_nominee()
        blockers += nominee_blockers

    st.subheader("Your quote")
    mode = "Annual"
    if cfg["installments"]:
        modes = list(PAY_MODES)
        mode = st.selectbox("Premium payment mode", modes, index=modes.index(cfg.get("default_mode", "Annual")))
    fin = finalize(res["net"], product, mode)
    show_quote(res, fin)

    st.subheader("Checkout (simulated)")
    method = st.radio("Payment method", PAYMENT_METHODS, horizontal=True)
    agree = st.checkbox("I confirm the details are correct and understand this is a prototype with simulated payments.")
    if st.button("Pay and issue policy", type="primary"):
        problems = blockers + ([] if agree else ["Please tick the confirmation box."])
        if problems:
            for msg in problems:
                st.error(msg)
        else:
            policy = create_policy(user, product, res, start, mode, method, nominee)
            store["policies"].append(policy)
            save_store(store)
            st.session_state.last_policy_id = policy["id"]
            st.rerun()

    last = next((p for p in store["policies"] if p["id"] == st.session_state.get("last_policy_id")), None)
    if last:
        st.success(f"Payment received (simulated). Policy {last['id']} has been issued.")
        data, filename, mime = build_document(last)
        st.download_button("Download policy schedule", data, file_name=filename, mime=mime)


def page_my_policies(user) -> None:
    st.header("My Policies")
    store = get_store()
    policies = my_policies(user)
    if not policies:
        st.info("No policies yet.")
        return
    icons = {"Active": "🟢", "Upcoming": "🟡", "Expired": "⚪", "Lapsed": "🔴", "Cancelled": "⚫"}
    for p in reversed(policies):
        status = policy_status(p)
        cfg = PRODUCTS[p["product"]]
        start, end = coverage_window(p)
        with st.expander(f"{icons[status]} {cfg['icon']} {p['product']} - {p['id']} - {status}"):
            rows = [(k, str(v)) for k, v in p["details"].items()]
            rows += [
                ("Sum insured", money(p["sum_insured"])),
                ("Cover period", f"{start:%d %b %Y} to {end:%d %b %Y}"),
                ("Premium mode", p["pay_mode"]),
                ("Instalments paid", f"{sum(1 for i in p['installments'] if i['paid_on'])} of {len(p['installments'])}"),
            ]
            if p.get("options"):
                rows.append(("Extra covers", ", ".join(p["options"])))
            if p.get("nominee"):
                rows.append(("Nominee", f"{p['nominee']['name']} ({p['nominee']['relationship']})"))
            st.dataframe(pd.DataFrame(rows, columns=["Item", "Value"]), hide_index=True)

            data, filename, mime = build_document(p)
            st.download_button("Download policy schedule", data, file_name=filename, mime=mime, key=f"dl_{p['id']}")

            if renewal_due(p, store):
                method = st.selectbox("Pay renewal with", PAYMENT_METHODS, key=f"rm_{p['id']}")
                if st.button(f"Renew with {int(RENEWAL_DISCOUNT * 100)}% loyalty discount", key=f"rn_{p['id']}"):
                    new = renew_policy(user, p, method)
                    store["policies"].append(new)
                    save_store(store)
                    st.session_state.flash = ("success", f"Policy renewed. New policy {new['id']} issued.")
                    st.rerun()

            if free_look_ok(p, store) and st.button("Cancel (free-look period)", key=f"cx_{p['id']}"):
                p["cancelled"] = True
                p["refund"] = max(0.0, paid_total(p) - POLICY_FEE)
                save_store(store)
                st.session_state.flash = ("success", f"Policy cancelled. Refund of {money(p['refund'], 2)} initiated (simulated).")
                st.rerun()


def renew_policy(user, old: dict, method: str) -> dict:
    res = res_from_policy(old)
    res["net"] *= 1 - RENEWAL_DISCOUNT
    res["details"]["Renewal of"] = old["id"]
    start = max(date.fromisoformat(old["end_date"]) + timedelta(days=1), date.today())
    return create_policy(user, old["product"], res, start, old["pay_mode"], method, old.get("nominee"), renewal_of=old["id"])


def page_pay_premiums(user) -> None:
    st.header("Pay Premiums")
    store = get_store()
    shown = False
    for p in reversed(my_policies(user)):
        due = next_due(p)
        if p.get("cancelled") or not due:
            continue
        shown = True
        overdue = date.fromisoformat(due["due"]) < date.today()
        title = f"{p['id']} - {p['product']} - next due {due['due']} ({money(due['amount'], 2)})"
        with st.expander(title + (" - OVERDUE" if overdue else "")):
            sched = pd.DataFrame([{
                "No.": i["no"], "Due date": i["due"], f"Amount ({CURRENCY})": f"{i['amount']:,.2f}",
                "Status": f"Paid on {i['paid_on']}" if i["paid_on"] else "Unpaid",
            } for i in p["installments"][:12]])
            st.dataframe(sched, hide_index=True)
            if len(p["installments"]) > 12:
                st.caption(f"Showing the first 12 of {len(p['installments'])} instalments.")
            method = st.selectbox("Payment method", PAYMENT_METHODS, key=f"pm_{p['id']}")
            if st.button("Pay next instalment", key=f"pay_{p['id']}"):
                pay_installment(due, method)
                save_store(store)
                st.session_state.flash = ("success", f"Instalment {due['no']} of {p['id']} paid. Receipt {due['receipt']}.")
                st.rerun()
    if not shown:
        st.info("Nothing to pay right now.")


def page_file_claim(user) -> None:
    st.header("File a Claim")
    store = get_store()
    policies = [p for p in my_policies(user) if not p.get("cancelled")]
    if not policies:
        st.info("You need a policy before you can file a claim.")
        return
    labels = {f"{p['id']} - {p['product']} ({policy_status(p)})": p for p in policies}
    policy = labels[st.selectbox("Select policy", list(labels))]
    catalog = claim_catalog(policy)
    ctype = st.selectbox("Type of claim", list(catalog) + [GENERAL_EXCLUDED])

    required = required_documents(policy, ctype)
    st.markdown("**Documents required:** " + ", ".join(required))
    attached = st.multiselect("Documents you are attaching", required)
    evidence = st.file_uploader("Upload evidence (optional in this demo)", type=["jpg", "jpeg", "png", "pdf"],
                                accept_multiple_files=True)

    c1, c2 = st.columns(2)
    incident_date = c1.date_input("Incident date", value=date.today(), max_value=date.today())
    incident_time = c2.time_input("Incident time", value=datetime.now().time().replace(second=0, microsecond=0))
    description = st.text_area("Describe what happened")
    amount = st.number_input(f"Claim amount ({CURRENCY})", 0, int(policy["sum_insured"]), 0, step=500)

    if st.button("Submit claim", type="primary"):
        missing = [d for d in required if d not in attached]
        if not description.strip():
            st.error("Please describe what happened.")
        elif missing:
            st.error("Missing documents: " + ", ".join(missing))
        else:
            incident_dt = datetime.combine(incident_date, incident_time)
            previous = sum(c["payout"] for c in store["claims"]
                           if c["policy_id"] == policy["id"] and c["status"] in ("Approved", "Paid"))
            status, payout, reason = evaluate_claim(policy, ctype, incident_dt, float(amount), previous)
            claim = {
                "id": uid("CLM"), "policy_id": policy["id"], "user_id": user["id"], "product": policy["product"],
                "claim_type": ctype, "incident_at": incident_dt.isoformat(timespec="minutes"),
                "description": description.strip(), "amount": float(amount), "documents": attached,
                "files": [f.name for f in evidence], "status": status, "payout": payout, "reason": reason,
                "filed_at": datetime.now().isoformat(timespec="seconds"),
            }
            store["claims"].append(claim)
            save_store(store)
            if status == "Approved":
                st.success(f"Claim {claim['id']} approved. Payout {money(payout, 2)} (simulated). {reason}")
            elif status == "Under review":
                st.warning(f"Claim {claim['id']} is under review. {reason} Provisional payout: {money(payout, 2)}.")
            else:
                st.error(f"Claim {claim['id']} rejected. {reason}")


def page_my_claims(user) -> None:
    st.header("My Claims")
    claims = my_claims(user)
    if not claims:
        st.info("No claims filed yet.")
        return
    icons = {"Approved": "✅", "Paid": "💰", "Rejected": "❌", "Under review": "⏳"}
    for c in reversed(claims):
        with st.expander(f"{icons.get(c['status'], '•')} {c['id']} - {c['claim_type']} - {c['status']}"):
            st.write(f"**Policy:** {c['policy_id']} ({c['product']})")
            st.write(f"**Incident:** {c['incident_at'].replace('T', ' ')}")
            st.write(f"**Claimed:** {money(c['amount'])}  |  **Payout:** {money(c['payout'], 2)}")
            st.write(f"**Decision note:** {c['reason']}")
            st.write(f"**Documents:** {', '.join(c['documents'])}")


# --------------------------------------------------------------------------
# Pages - admin
# --------------------------------------------------------------------------
def page_admin_dashboard(user) -> None:
    st.header("Admin Dashboard")
    store = get_store()
    policies, claims = store["policies"], store["claims"]
    premium = sum(paid_total(p) for p in policies)
    paid_out = sum(c["payout"] for c in claims if c["status"] in ("Approved", "Paid"))
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("Customers", sum(1 for u in store["users"] if u["role"] == "customer"))
    c2.metric("Policies", len(policies))
    c3.metric("Premium collected", money(premium))
    c4.metric("Claims approved / paid", money(paid_out))
    c5, c6, c7 = st.columns(3)
    c5.metric("Active policies", sum(1 for p in policies if policy_status(p) == "Active"))
    c6.metric("Claims under review", sum(1 for c in claims if c["status"] == "Under review"))
    c7.metric("Loss ratio", f"{(paid_out / premium * 100):.1f}%" if premium else "-")

    if policies:
        by_product: dict[str, float] = {}
        for p in policies:
            by_product[p["product"]] = by_product.get(p["product"], 0.0) + paid_total(p)
        st.subheader("Premium collected by product")
        st.bar_chart(pd.Series(by_product, name="Premium"))
    if claims:
        st.subheader("Claims by status")
        st.bar_chart(pd.Series(Counter(c["status"] for c in claims), name="Claims"))
    if not policies and not claims:
        st.info("No data yet. Register a customer account and buy a policy to see the dashboard fill up.")


def page_admin_claims(user) -> None:
    st.header("Manage Claims")
    store = get_store()
    flt = st.selectbox("Show", ["Under review", "Approved", "Paid", "Rejected", "All"])
    claims = [c for c in reversed(store["claims"]) if flt == "All" or c["status"] == flt]
    if not claims:
        st.info("No claims in this list.")
        return
    for c in claims:
        with st.expander(f"{c['id']} - {c['product']} - {c['claim_type']} - {c['status']}"):
            st.write(f"**Customer:** {user_name(c['user_id'])}  |  **Policy:** {c['policy_id']}")
            st.write(f"**Incident:** {c['incident_at'].replace('T', ' ')}")
            st.write(f"**Description:** {c['description']}")
            st.write(f"**Claimed:** {money(c['amount'])}  |  **Provisional payout:** {money(c['payout'], 2)}")
            st.write(f"**Documents:** {', '.join(c['documents'])}")
            st.write(f"**System note:** {c['reason']}")
            if c["status"] == "Under review":
                note = st.text_input("Decision note (optional)", key=f"note_{c['id']}")
                a, r = st.columns(2)
                if a.button("Approve", key=f"ap_{c['id']}"):
                    c["status"] = "Approved"
                    c["reason"] = note or "Approved by claims officer."
                    save_store(store)
                    st.rerun()
                if r.button("Reject", key=f"rj_{c['id']}"):
                    c["status"], c["payout"] = "Rejected", 0.0
                    c["reason"] = note or "Rejected by claims officer."
                    save_store(store)
                    st.rerun()
            elif c["status"] == "Approved" and st.button("Mark as paid (simulated)", key=f"pd_{c['id']}"):
                c["status"] = "Paid"
                save_store(store)
                st.rerun()


def page_admin_records(user) -> None:
    st.header("Policies & Customers")
    store = get_store()
    st.subheader("All policies")
    if store["policies"]:
        st.dataframe(pd.DataFrame([{
            "Policy": p["id"], "Customer": user_name(p["user_id"]), "Product": p["product"],
            "Status": policy_status(p), "Sum insured": money(p["sum_insured"]),
            "Premium paid": money(paid_total(p), 2), "Ends": p["end_date"],
        } for p in reversed(store["policies"])]), hide_index=True)
    else:
        st.write("No policies yet.")
    st.subheader("Customers")
    customers = [u for u in store["users"] if u["role"] == "customer"]
    if customers:
        st.dataframe(pd.DataFrame([{
            "Name": u["name"], "CNIC": u["cnic"], "Mobile": u["phone"], "Email": u["email"], "City": u["city"],
            "Policies": sum(1 for p in store["policies"] if p["user_id"] == u["id"]), "Joined": u["created"],
        } for u in customers]), hide_index=True)
    else:
        st.write("No customers yet.")


def page_admin_leads(user) -> None:
    st.header("Callback Requests")
    leads = get_store()["leads"]
    if leads:
        st.dataframe(pd.DataFrame(list(reversed(leads))).drop(columns=["id"]), hide_index=True)
    else:
        st.info("No callback requests yet.")


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------
def main() -> None:
    st.set_page_config(page_title=APP_NAME, page_icon="🛡️", layout="wide")
    st.session_state.store = load_store()
    user = current_user()

    st.sidebar.title(f"🛡️ {APP_NAME}")
    if user is None:
        pages = {"Home": page_home, "Our Products": page_products, "Contact Us": page_contact,
                 "Login / Register": page_auth}
    elif user["role"] == "admin":
        pages = {"Admin Dashboard": page_admin_dashboard, "Manage Claims": page_admin_claims,
                 "Policies & Customers": page_admin_records, "Callback Requests": page_admin_leads}
    else:
        pages = {"Dashboard": page_dashboard, "Buy Insurance": page_buy, "My Policies": page_my_policies,
                 "Pay Premiums": page_pay_premiums, "File a Claim": page_file_claim, "My Claims": page_my_claims,
                 "Our Products": page_products, "Contact Us": page_contact}
    choice = st.sidebar.radio("Menu", list(pages))

    if user:
        st.sidebar.divider()
        st.sidebar.write(f"Signed in as **{user['name']}** ({user['role']})")
        if st.sidebar.button("Logout"):
            st.session_state.pop("user_id", None)
            st.rerun()

    flash = st.session_state.pop("flash", None)
    if flash:
        getattr(st, flash[0])(flash[1])
    st.caption("Prototype - simulated payments and claims. Not a real insurance service.")
    pages[choice](user)


if __name__ == "__main__":
    main()
