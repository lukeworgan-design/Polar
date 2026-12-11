"""
bot.py - Polar Running Coach Telegram Bot
Athlete: Luke Worgan | Watch: Polar Grit X2 | Deployed: Railway.app
"""

import os
import re
import io
import json
import base64
import logging
import threading
import time
import requests
from datetime import datetime, timedelta, timezone
from supabase import create_client
import anthropic
import telebot

try:
    import fitparse
except ImportError:
    fitparse = None

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger(__name__)

TELEGRAM_TOKEN      = os.environ["TELEGRAM_TOKEN"]
ANTHROPIC_API_KEY   = os.environ["ANTHROPIC_API_KEY"]
POLAR_ACCESS_TOKEN  = os.environ["POLAR_ACCESS_TOKEN"]
POLAR_CLIENT_ID     = os.environ["POLAR_CLIENT_ID"]
POLAR_CLIENT_SECRET = os.environ["POLAR_CLIENT_SECRET"]
POLAR_USER_ID       = os.environ["POLAR_USER_ID"]
YOUR_TELEGRAM_ID    = int(os.environ["YOUR_TELEGRAM_ID"])
GROUP_CHAT_ID       = -5260916370
SUPABASE_URL        = os.environ["SUPABASE_URL"].rstrip("/")
SUPABASE_KEY        = os.environ["SUPABASE_KEY"]

bot      = telebot.TeleBot(TELEGRAM_TOKEN)
claude   = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)
supabase = create_client(SUPABASE_URL, SUPABASE_KEY)

# ── ATHLETE CONTEXT — edit this block, nothing else ──────────────────────────
# All physiology, life constraints, kit, and goals live here.
# Every function and prompt reads from this dict.
ATHLETE = {
    # Identity
    "name":       "Luke",
    "dob":        "1989-03-03",    # age computed at runtime
    "height_cm":  167,
    # weight pulled live from wellness_checkins; this is a fallback only
    "weight_kg_fallback": 78,

    # Physiology — HR thresholds drive all training zone logic
    "vo2max":        55,
    "max_hr":        198,
    # resting_hr_baseline: 28-day rolling average computed at runtime;
    # this fallback is only used if no continuous HR data exists
    "resting_hr_fallback": 47,
    "aerobic_thr":   149,
    "anaerobic_thr": 178,
    # FTP removed — power zones not actively used in coaching

    # Kit
    "watch": "Polar Grit X2",
    "kit":   "1×20kg kettlebell, mat, ice bath, GOWOD subscription",

    # Recent form / identity
    "background": (
        "Experienced trail ultrarunner. Peer-level athlete — skip the basics. "
        "Cotswold Way Ultra 100km (13 Jun 2026, completed). Trailblazerz 100km (completed). "
        "Zone 2 base suits me. Fasted early-morning runs are normal."
    ),

    # Current phase
    "phase": (
        "Consistency, not fitness. NOT in a race block. "
        "Keep the engine ticking through a demanding life phase."
    ),

    # Long-horizon goal (hold lightly — no build pressure now)
    "horizon": "100-miler ~2027 (Centurion / Beacons Way candidates).",

    # Known patterns — never misread these
    "known_patterns": (
        "Sunday 2km = junior parkrun with son Billy (6yo). Family outing — debrief it warmly "
        "as a dad-and-kid run, celebrate it, but NEVER question the pace or treat it as "
        "training data. The slow pace is Billy's pace. That's the whole point."
    ),

    # Life constraints — respect absolutely
    "newborn_dob": "2026-08-10",   # youngest child's birthdate; age computed at runtime
    "constraints_static": (
        "Father of three. "
        "Training window: 5am Mon–Fri, ~1 hour. "
        "Weekends: protected family time — NO sessions, no long runs, no assumptions. "
        "Missed/shortened sessions are EXPECTED — adapt without guilt."
    ),

    # Voice
    "voice": (
        "Talk to Luke like a mate who happens to know his training data inside out. "
        "Not a coach report — a text from a friend who's been watching. "
        "Use his name sometimes. Reference things you both know: the baby weeks, the 5am grind, specific sessions from the last few weeks. "
        "Casual language: contractions, short sentences, the odd rhetorical question. "
        "No corporate phrases: never 'it's worth noting', 'it's important to', 'ensure you', 'it appears', 'solid effort'. "
        "Skip intros — don't start with 'Good run' or 'Nice work', just get into it. "
        "Swear if it feels right. Be direct. If something is good, say why it matters, don't just say it's good. "
        "If something needs flagging, say it straight without wrapping it in softeners. "
        "Value showing up over pace. A short session done beats a long session skipped."
    ),

    # Session menu (weekday 5am, ~1hr)
    "session_menu": "Run (easy Z2 / tempo / intervals) | Kettlebell | GOWOD mobility | Ice bath recovery | Rest",

    # Nutrition — weight management with training load
    "nutrition": (
        "Goal: body composition maintenance — lean but properly fuelled. "
        "Rest day targets: ~2200 kcal / 140g protein. "
        "Training day targets: ~2600 kcal / 160g protein. "
        "Fasted 5am sessions are normal — prioritise refuel within 60min post-session. "
        "Note any under-fuelling patterns relative to load."
    ),
}

def _live_resting_hr() -> int:
    """28-day rolling average of min_hr from continuous HR data, or fallback."""
    try:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=28)).strftime("%Y-%m-%d")
        rows   = supabase.table("polar_continuous_hr").select("min_hr").gte("date", cutoff).execute()
        vals   = [r["min_hr"] for r in (rows.data or []) if r.get("min_hr")]
        if vals:
            return round(sum(vals) / len(vals))
    except Exception:
        pass
    return ATHLETE["resting_hr_fallback"]

POLAR_V4_BASE = "https://www.polaraccesslink.com/v4"

def sync_weight_from_polar(days_back: int = 30) -> int:
    """Sync weight from Polar. Sources in priority order:
    1. AccessLink v4 calendar (requires v4 re-auth — 401 until then)
    2. AccessLink v3 user profile weight (live, updates when Balance syncs)
    Returns number of new rows upserted."""
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    h     = {**polar_headers(), "Accept": "application/json"}
    count = 0

    # ── Source 1: v4 calendar (daily time-series) ────────────────────────────
    try:
        date_from = (datetime.now(timezone.utc).date() - timedelta(days=days_back)).strftime("%Y-%m-%d")
        for url in [
            f"{POLAR_V4_BASE}/users/{POLAR_USER_ID}/calendar?features=WEIGHT&from={date_from}&to={today}",
            f"{POLAR_V4_BASE}/users/{POLAR_USER_ID}/calendar?features=WEIGHT,PHYSICAL_INFORMATION&from={date_from}&to={today}",
        ]:
            r = requests.get(url, headers=h, timeout=15)
            if r.status_code != 200:
                continue
            data    = r.json()
            entries = (data.get("calendar-entries") or data.get("calendarEntries") or
                       data.get("entries") or (data if isinstance(data, list) else []))
            for entry in entries:
                date_str = (entry.get("date") or entry.get("day") or "")[:10]
                if not date_str:
                    continue
                wv = (entry.get("weight") or entry.get("weight_kg") or
                      (entry.get("features") or {}).get("weight") or None)
                if isinstance(wv, dict):
                    wv = wv.get("value") or wv.get("weight_kg")
                if wv is None:
                    continue
                try:
                    kg = float(wv)
                except (TypeError, ValueError):
                    continue
                supabase.table("polar_weight").upsert(
                    {"date": date_str, "weight_kg": kg, "source": "polar_v4"},
                    on_conflict="date"
                ).execute()
                count += 1
            if count:
                log.info(f"Weight v4: {count} entries")
                return count
    except Exception as e:
        log.error(f"Weight v4 error: {e}")

    # ── Source 2: v3 user profile (single current value) ────────────────────
    try:
        r = requests.get(f"{POLAR_BASE}/users/{POLAR_USER_ID}", headers=h, timeout=10)
        if r.status_code == 200:
            profile = r.json()
            kg = profile.get("weight")
            if kg:
                kg = float(kg)
                supabase.table("polar_weight").upsert(
                    {"date": today, "weight_kg": kg, "source": "polar_v3_profile"},
                    on_conflict="date"
                ).execute()
                log.info(f"Weight v3 profile: {kg}kg → {today}")
                return 1
    except Exception as e:
        log.error(f"Weight v3 profile error: {e}")

    return count


def _live_weight_kg() -> float:
    """Latest weight: Polar v4 first, then manual check-in, then fallback."""
    try:
        row = supabase.table("polar_weight").select("weight_kg").order("date", desc=True).limit(1).execute()
        if row.data and row.data[0].get("weight_kg"):
            return float(row.data[0]["weight_kg"])
    except Exception:
        pass
    try:
        row = supabase.table("wellness_checkins").select("weight_kg").order("date", desc=True).limit(1).execute()
        if row.data and row.data[0].get("weight_kg"):
            return float(row.data[0]["weight_kg"])
    except Exception:
        pass
    return ATHLETE["weight_kg_fallback"]

def _weight_trend() -> dict:
    """Return weight trend over 7 and 28 days from polar_weight + wellness_checkins.
    Returns: {current, avg_7d, avg_28d, trend_7d, n_readings, entries}"""
    try:
        cutoff_28 = (datetime.now(timezone.utc).date() - timedelta(days=28)).strftime("%Y-%m-%d")
        rows_p = supabase.table("polar_weight").select("date,weight_kg").gte("date", cutoff_28).order("date", desc=True).execute().data or []
        rows_w = supabase.table("wellness_checkins").select("date,weight_kg").gte("date", cutoff_28).order("date", desc=True).execute().data or []
        # Merge, prefer polar_weight on same date
        by_date = {}
        for r in rows_w:
            if r.get("weight_kg"):
                by_date[r["date"]] = float(r["weight_kg"])
        for r in rows_p:
            if r.get("weight_kg"):
                by_date[r["date"]] = float(r["weight_kg"])  # polar wins
        if not by_date:
            return {}
        entries  = sorted(by_date.items())  # [(date, kg), ...]
        current  = entries[-1][1]
        cutoff_7 = (datetime.now(timezone.utc).date() - timedelta(days=7)).strftime("%Y-%m-%d")
        vals_7   = [v for d, v in entries if d >= cutoff_7]
        vals_28  = [v for _, v in entries]
        avg_7d   = round(sum(vals_7)  / len(vals_7),  1) if vals_7  else None
        avg_28d  = round(sum(vals_28) / len(vals_28), 1) if vals_28 else None
        # Simple linear trend over 7d: positive = gaining, negative = losing
        trend_7d = None
        if len(vals_7) >= 3:
            n    = len(vals_7)
            xs   = list(range(n))
            x_m  = sum(xs) / n
            y_m  = sum(vals_7) / n
            num  = sum((x - x_m) * (y - y_m) for x, y in zip(xs, vals_7))
            den  = sum((x - x_m) ** 2 for x in xs)
            trend_7d = round(num / den * 7, 2) if den else 0  # kg per week
        return {
            "current":  current,
            "avg_7d":   avg_7d,
            "avg_28d":  avg_28d,
            "trend_7d": trend_7d,   # kg/week; + = gaining, - = losing
            "n_readings": len(entries),
            "entries":  entries,
        }
    except Exception as e:
        log.error(f"_weight_trend error: {e}")
        return {}


def _baby_age_weeks() -> int:
    dob = datetime.strptime(ATHLETE["newborn_dob"], "%Y-%m-%d").date()
    return (datetime.now(timezone.utc).date() - dob).days // 7

# ── WEEK PLAN HELPERS ─────────────────────────────────────────────────────────

def _week_monday(ref=None) -> str:
    d = ref or datetime.now(timezone.utc).date()
    return (d - timedelta(days=d.weekday())).strftime("%Y-%m-%d")

def _get_week_plan(week_start: str) -> list:
    try:
        rows = supabase.table("weekly_plans").select("*").eq("week_start", week_start).order("day_date").execute()
        return rows.data or []
    except Exception:
        return []

def _get_today_plan_entry(today_str: str) -> dict | None:
    try:
        ws  = _week_monday(datetime.strptime(today_str, "%Y-%m-%d").date())
        row = supabase.table("weekly_plans").select("*").eq("week_start", ws).eq("day_date", today_str).limit(1).execute()
        return row.data[0] if row.data else None
    except Exception:
        return None

def _mark_plan_complete(today_str: str, exercise_id: str = ""):
    try:
        ws = _week_monday(datetime.strptime(today_str, "%Y-%m-%d").date())
        supabase.table("weekly_plans").update({
            "completed": True, "completed_exercise_id": exercise_id,
        }).eq("week_start", ws).eq("day_date", today_str).execute()
    except Exception as e:
        log.error(f"Plan mark complete: {e}")

def _save_week_plan(entries: list):
    """entries: [{day_date: str, session_label: str}]"""
    try:
        for e in entries:
            ws = _week_monday(datetime.strptime(e["day_date"], "%Y-%m-%d").date())
            supabase.table("weekly_plans").upsert({
                "week_start":    ws,
                "day_date":      e["day_date"],
                "session_label": e["session_label"],
                "completed":     False,
            }, on_conflict="week_start,day_date").execute()
    except Exception as e:
        log.error(f"Save week plan: {e}")

def _format_week_plan_block(plan_rows: list, today_str: str) -> str:
    if not plan_rows:
        return ""
    lines = []
    for row in plan_rows:
        d     = row["day_date"]
        label = row.get("session_label", "?")
        dow   = datetime.strptime(d, "%Y-%m-%d").strftime("%a")
        if row.get("completed"):
            lines.append(f"✅ {dow}: {label}")
        elif d == today_str:
            lines.append(f"▶️ {dow}: {label}  ← today")
        elif d > today_str:
            lines.append(f"⬜ {dow}: {label}")
        else:
            lines.append(f"⬛ {dow}: {label}")  # past, not completed
    return "\n".join(lines)

def _parse_plan_text(text: str, week_start: str) -> list:
    """Parse free-text day plan into [{day_date, session_label}]."""
    day_map = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4}
    entries = []
    base    = datetime.strptime(week_start, "%Y-%m-%d").date()
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = re.split(r"[:–-]", line, maxsplit=1)
        if len(parts) < 2:
            continue
        key   = parts[0].strip().lower()[:3]
        label = parts[1].strip()
        if key in day_map:
            day_date = (base + timedelta(days=day_map[key])).strftime("%Y-%m-%d")
            entries.append({"day_date": day_date, "session_label": label})
    return entries


# ── NUTRITION HELPERS ─────────────────────────────────────────────────────────

def _meal_label_from_time() -> str:
    """Return a meal label based on current BST time (UTC+1)."""
    hour = (datetime.now(timezone.utc).hour + 1) % 24  # approximate BST
    if 5  <= hour < 10: return "breakfast"
    if 10 <= hour < 12: return "mid-morning snack"
    if 12 <= hour < 15: return "lunch"
    if 15 <= hour < 18: return "afternoon snack"
    if 18 <= hour < 22: return "dinner"
    return "late snack"


def save_food_log(description: str, image_b64: str = None, mime_type: str = "image/jpeg"):
    """Send meal to Claude for macro estimation, save to nutrition_logs table."""
    try:
        today_str    = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        meal_label   = _meal_label_from_time()
        nutr_context = ATHLETE["nutrition"]
        meal_hint    = f"This is likely {meal_label} based on time of day. Use that to inform portion and context."

        if image_b64:
            user_content = [
                {"type": "image", "source": {"type": "base64", "media_type": mime_type, "data": image_b64}},
                {"type": "text", "text": (
                    f"Estimate macros for this meal/food photo.\n"
                    f"Athlete context: {nutr_context}\n"
                    f"{meal_hint}\n"
                    f"Additional info: {description}\n\n"
                    "If this is NOT food, respond with exactly: NOT_FOOD\n"
                    "Otherwise respond ONLY with JSON:\n"
                    '{"calories_kcal": <int>, "protein_g": <float>, "carbs_g": <float>, "fat_g": <float>, "description": "<meal label, e.g. breakfast: porridge and banana>"}'
                )},
            ]
        else:
            user_content = (
                f"Estimate macros for this meal/food.\n"
                f"Athlete context: {nutr_context}\n"
                f"{meal_hint}\n"
                f"Food: {description}\n\n"
                "Respond ONLY with JSON:\n"
                '{"calories_kcal": <int>, "protein_g": <float>, "carbs_g": <float>, "fat_g": <float>, "description": "<meal label>"}'
            )

        resp = claude.messages.create(
            model="claude-sonnet-4-6", max_tokens=300,
            system=f"You are a sports nutritionist. {nutr_context}",
            messages=[{"role": "user", "content": user_content}],
        )
        raw = resp.content[0].text.strip()
        if raw.strip() == "NOT_FOOD":
            return None
        raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.MULTILINE).strip()
        data = json.loads(raw)
        supabase.table("nutrition_logs").insert({
            "date":          today_str,
            "description":   data.get("description", description[:200]),
            "calories_kcal": int(data.get("calories_kcal") or 0),
            "protein_g":     float(data.get("protein_g") or 0),
            "carbs_g":       float(data.get("carbs_g") or 0),
            "fat_g":         float(data.get("fat_g") or 0),
        }).execute()
        return data
    except Exception as e:
        log.error(f"save_food_log error: {e}")
        return None


def _get_yesterday_nutrition() -> dict | None:
    """Return totals for yesterday from nutrition_logs, or None if no data."""
    try:
        yesterday = (datetime.now(timezone.utc).date() - timedelta(days=1)).strftime("%Y-%m-%d")
        rows = supabase.table("nutrition_logs").select(
            "calories_kcal,protein_g,carbs_g,fat_g,description"
        ).eq("date", yesterday).execute().data or []
        if not rows:
            return None
        return {
            "date":          yesterday,
            "calories_kcal": sum(r.get("calories_kcal") or 0 for r in rows),
            "protein_g":     sum(r.get("protein_g") or 0 for r in rows),
            "carbs_g":       sum(r.get("carbs_g") or 0 for r in rows),
            "fat_g":         sum(r.get("fat_g") or 0 for r in rows),
            "meals":         len(rows),
            "labels":        [r.get("description", "") for r in rows],
        }
    except Exception as e:
        log.error(f"_get_yesterday_nutrition error: {e}")
        return None


# Derived helpers — read from ATHLETE, never hardcode elsewhere
def athlete_age() -> int:
    dob = datetime.strptime(ATHLETE["dob"], "%Y-%m-%d").date()
    today = datetime.now(timezone.utc).date()
    return today.year - dob.year - ((today.month, today.day) < (dob.month, dob.day))

# ── MODULE CONSTANTS ──────────────────────────────────────────────────────────
RUNNING_SPORTS = {"RUNNING", "TRAIL_RUNNING", "TREADMILL_RUNNING"}
ALLOWED_SPORTS = RUNNING_SPORTS | {
    "STRENGTH_TRAINING", "FUNCTIONAL_TRAINING", "FLEXIBILITY_TRAINING",
    "YOGA", "STRETCHING", "CORE", "CROSS_TRAINING", "BOOTCAMP", "OTHER",
}
POLAR_BASE          = "https://www.polaraccesslink.com/v3"
RESTING_HR_BASELINE = ATHLETE["resting_hr_fallback"]
AEROBIC_THRESHOLD   = ATHLETE["aerobic_thr"]
ANAEROBIC_THRESHOLD = ATHLETE["anaerobic_thr"]
MAX_HR              = ATHLETE["max_hr"]

BRIEF_HOUR_UTC = int(os.environ.get("BRIEF_HOUR_UTC", "4"))  # 04:00 UTC = 05:00 BST

debriefed_today:    set = set()
alerts_fired_today: set = set()

# ── HELPERS ────────────────────────────────────────────────────────────────

def polar_headers():
    return {"Authorization": f"Bearer {POLAR_ACCESS_TOKEN}", "Accept": "application/json"}

def parse_pt_seconds(pt: str) -> float:
    if not pt: return 0.0
    m = re.match(r"PT([\d.]+)S$", pt)
    if m: return float(m.group(1))
    hours = re.search(r"(\d+)H", pt)
    mins  = re.search(r"(\d+)M", pt)
    secs  = re.search(r"([\d.]+)S", pt)
    total = 0.0
    if hours: total += float(hours.group(1)) * 3600
    if mins:  total += float(mins.group(1)) * 60
    if secs:  total += float(secs.group(1))
    return total

def _parse_pt_to_seconds(pt) -> int:
    if pt is None: return 0
    if isinstance(pt, (int, float)): return int(pt)
    pt = str(pt).strip()
    if not pt.startswith("PT"):
        try: return int(float(pt))
        except: return 0
    h = re.search(r"(\d+)H", pt)
    m = re.search(r"(\d+)M", pt)
    s = re.search(r"([\d.]+)S", pt)
    total = 0
    if h: total += int(h.group(1)) * 3600
    if m: total += int(m.group(1)) * 60
    if s: total += int(float(s.group(1)))
    return total

def seconds_to_pace(seconds: float) -> str:
    if not seconds or seconds <= 0: return "N/A"
    return f"{int(seconds // 60)}:{int(seconds % 60):02d}/km"

def sf(v):
    try: return float(v) if v not in (None, "", "N/A") else None
    except: return None

def si(v):
    try: return int(float(v)) if v not in (None, "", "N/A") else None
    except: return None

def days_to_next_race() -> str:
    """Return a string like '42 days to Cheltenham Half' or 'No race scheduled'."""
    try:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        goals = supabase.table("goals").select("race_name,race_date").eq("active", True).gte("race_date", today).order("race_date").limit(1).execute()
        if goals.data:
            g    = goals.data[0]
            d    = datetime.strptime(g["race_date"], "%Y-%m-%d").date()
            days = (d - datetime.now(timezone.utc).date()).days
            return f"{days} days to {g['race_name']}"
    except Exception:
        pass
    return "No race scheduled"

def recharge_emoji(status: str) -> str:
    if not status: return "⚪"
    s = status.upper()
    if "EXCELLENT" in s: return "🟢"
    if "GOOD" in s:      return "🟢"
    if "MODERATE" in s:  return "🟡"
    if "LOW" in s:       return "🔴"
    if "POOR" in s:      return "🔴"
    return "⚪"

def load_emoji(status: str) -> str:
    if not status: return "⚪"
    s = status.upper()
    if "PRODUCTIVE" in s:   return "🟢"
    if "MAINTAINING" in s:  return "🟡"
    if "OVERREACHING" in s: return "🔴"
    if "DETRAINING" in s:   return "⬇️"
    if "RECOVERY" in s:     return "🔵"
    return "⚪"

def grade_emoji(grade) -> str:
    if grade is None: return "⚪"
    g = float(grade) if grade else 0
    if g >= 8: return "🟢"
    if g >= 6: return "🟡"
    if g >= 4: return "🟠"
    return "🔴"

def readiness_emoji(score: float) -> str:
    if score >= 8: return "🟢"
    if score >= 6: return "🟡"
    if score >= 4: return "🟠"
    return "🔴"

_SPORT_EMOJI = {
    "RUNNING": "🏃", "TRAIL_RUNNING": "🏔️", "TREADMILL_RUNNING": "⚙️",
    "STRENGTH_TRAINING": "💪", "FUNCTIONAL_TRAINING": "💪", "KETTLEBELL_TRAINING": "💪",
    "CORE": "💪", "BOOTCAMP": "💪", "CROSS_TRAINING": "🏋️",
    "YOGA": "🧘", "FLEXIBILITY_TRAINING": "🧘", "STRETCHING": "🧘",
    "CYCLING": "🚴", "SWIMMING": "🏊", "ROWING": "🚣",
    "OTHER": "💪", "OTHER_INDOOR": "💪",
}
_SPORT_DISPLAY = {
    "RUNNING": "Run", "TRAIL_RUNNING": "Trail Run", "TREADMILL_RUNNING": "Treadmill Run",
    "STRENGTH_TRAINING": "Strength Training", "FUNCTIONAL_TRAINING": "Functional Training",
    "KETTLEBELL_TRAINING": "Kettlebell", "CORE": "Core", "BOOTCAMP": "Bootcamp",
    "CROSS_TRAINING": "Cross Training", "YOGA": "Yoga",
    "FLEXIBILITY_TRAINING": "Flexibility", "STRETCHING": "Stretching",
    "CYCLING": "Cycling", "SWIMMING": "Swimming", "ROWING": "Rowing",
}

def sport_emoji(sport: str) -> str:
    if not sport: return "🏃"
    return _SPORT_EMOJI.get(sport.upper(), "🏃" if "RUN" in sport.upper() else "💪")

def sport_display(sport: str, plan_label: str = None) -> str:
    """Human-readable sport name; falls back to plan label for OTHER/unknown."""
    if not sport: return plan_label or "Session"
    name = _SPORT_DISPLAY.get(sport.upper())
    if name: return name
    if sport.upper() in ("OTHER", "OTHER_INDOOR", "OTHER_OUTDOOR"):
        return plan_label or "Gym Session"
    return sport.replace("_", " ").title()

def fmt_date(date_str: str) -> str:
    try: return datetime.fromisoformat(date_str[:10]).strftime("%-d %b")
    except: return date_str[:10]

def get_latest_run_with_splits():
    try:
        runs = supabase.table("polar_exercises").select("polar_exercise_id,date,distance_meters,sport").order("date", desc=True).limit(30).execute()
        for run in runs.data:
            check = supabase.table("polar_km_splits").select("id").eq("exercise_id", run["polar_exercise_id"]).limit(1).execute()
            if check.data: return run
    except Exception as e:
        log.error(f"get_latest_run_with_splits error: {e}")
    return None

def detect_history_request(text: str):
    text = text.lower()
    m = re.search(r"last\s+(\d+)\s+runs?", text)
    if m: return min(int(m.group(1)), 200)
    m = re.search(r"last\s+(\d+)\s+months?", text)
    if m: return min(int(m.group(1)) * 30, 365)
    if "last month" in text: return 30
    if "last 3 months" in text or "last three months" in text: return 90
    if "last 6 months" in text or "last six months" in text: return 180
    if "all" in text and ("run" in text or "history" in text): return 200
    return None

def detect_recovery_window(text: str) -> int:
    text = text.lower()
    m = re.search(r"last\s+(\d+)\s+(?:days?|nights?)", text)
    if m: return min(int(m.group(1)), 90)
    if "last month" in text: return 30
    if "last 2 weeks" in text or "last two weeks" in text: return 14
    if "last week" in text: return 7
    return 7

# ── INTELLIGENCE ENGINE ────────────────────────────────────────────────────

def compute_readiness_score() -> dict:
    scores   = {}
    raw_data = {}
    try:
        sw = supabase.table("polar_sleepwise").select("date,grade,grade_classification").order("date", desc=True).limit(1).execute()
        if sw.data and sw.data[0].get("grade") is not None:
            grade = float(sw.data[0]["grade"])
            raw_data["sw_grade"] = grade
            scores["sleepwise"] = min(grade / 10.0, 1.0)
        else:
            scores["sleepwise"] = 0.6
    except:
        scores["sleepwise"] = 0.6

    try:
        cl = supabase.table("polar_cardio_load").select("date,cardio_load_ratio,cardio_load_status").order("date", desc=True).limit(1).execute()
        if cl.data and cl.data[0].get("cardio_load_ratio") is not None:
            ratio = float(cl.data[0]["cardio_load_ratio"])
            raw_data["load_ratio"]  = ratio
            raw_data["load_status"] = cl.data[0].get("cardio_load_status", "")
            if ratio < 0.6:    cl_score = 0.5
            elif ratio < 0.8:  cl_score = 0.7
            elif ratio <= 1.1: cl_score = 1.0
            elif ratio <= 1.3: cl_score = 0.6
            else:              cl_score = 0.2
            scores["cardio_load"] = cl_score
        else:
            scores["cardio_load"] = 0.6
    except:
        scores["cardio_load"] = 0.6

    try:
        chr_data = supabase.table("polar_continuous_hr").select("date,min_hr").order("date", desc=True).limit(3).execute()
        if chr_data.data:
            hr_vals = [r["min_hr"] for r in chr_data.data if r.get("min_hr")]
            if hr_vals:
                avg_resting = sum(hr_vals) / len(hr_vals)
                raw_data["avg_resting_hr"] = round(avg_resting, 1)
                elevation = avg_resting - RESTING_HR_BASELINE
                if elevation <= 0:    hr_score = 1.0
                elif elevation <= 3:  hr_score = 0.85
                elif elevation <= 6:  hr_score = 0.65
                elif elevation <= 10: hr_score = 0.4
                else:                 hr_score = 0.2
                scores["resting_hr"] = hr_score
            else:
                scores["resting_hr"] = 0.6
        else:
            scores["resting_hr"] = 0.6
    except:
        scores["resting_hr"] = 0.6

    try:
        hrv_data = supabase.table("polar_hrv").select("date,hrv_avg").order("date", desc=True).limit(14).execute()
        if hrv_data.data and len(hrv_data.data) >= 4:
            this_week_hrv = [r["hrv_avg"] for r in hrv_data.data[:7]  if r.get("hrv_avg")]
            last_week_hrv = [r["hrv_avg"] for r in hrv_data.data[7:14] if r.get("hrv_avg")]
            if this_week_hrv and last_week_hrv:
                this_avg = sum(this_week_hrv) / len(this_week_hrv)
                last_avg = sum(last_week_hrv) / len(last_week_hrv)
                raw_data["hrv_this_week"] = round(this_avg, 1)
                raw_data["hrv_last_week"] = round(last_avg, 1)
                pct_change = (this_avg - last_avg) / last_avg if last_avg else 0
                if pct_change >= 0.05:    hrv_score = 1.0
                elif pct_change >= -0.05: hrv_score = 0.8
                elif pct_change >= -0.10: hrv_score = 0.55
                else:                     hrv_score = 0.3
                scores["hrv"] = hrv_score
            else:
                scores["hrv"] = 0.6
        else:
            scores["hrv"] = 0.6
    except:
        scores["hrv"] = 0.6

    try:
        today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        well = supabase.table("wellness_checkins").select("date,fatigue_score,sleep_score,mood_score").order("date", desc=True).limit(1).execute()
        if well.data and well.data[0].get("date") == today_str:
            w        = well.data[0]
            fatigue  = w.get("fatigue_score") or 5
            sleep_sc = w.get("sleep_score")   or 5
            mood     = w.get("mood_score")    or 5
            well_mod = (10 - fatigue + sleep_sc + mood) / 30.0 - 0.5
            raw_data["wellness_mod"] = round(well_mod, 2)
        else:
            well_mod = 0
    except:
        well_mod = 0

    weighted = (
        scores.get("sleepwise",   0.6) * 0.30 +
        scores.get("cardio_load", 0.6) * 0.30 +
        scores.get("resting_hr",  0.6) * 0.20 +
        scores.get("hrv",         0.6) * 0.20
    )
    raw_score = weighted + well_mod
    final     = max(1.0, min(10.0, round(raw_score * 10, 1)))
    if final >= 8:   label = "Excellent — go hard"
    elif final >= 6: label = "Good — train as planned"
    elif final >= 5: label = "Moderate — reduce intensity"
    elif final >= 3: label = "Poor — easy only"
    else:            label = "Very poor — rest day"
    return {"score": final, "label": label, "components": scores, "raw_data": raw_data}


def recommend_session(readiness: dict) -> str:
    """Readiness-led recommendation for a ~1hr weekday 5am slot."""
    score = readiness["score"]
    ratio = readiness["raw_data"].get("load_ratio", 1.0)

    # Check days since last run to catch detraining
    try:
        last_run = supabase.table("polar_exercises").select("date").in_("sport", list(RUNNING_SPORTS)).order("date", desc=True).limit(1).execute()
        if last_run.data:
            last_run_days = (datetime.now(timezone.utc).date() - datetime.strptime(last_run.data[0]["date"][:10], "%Y-%m-%d").date()).days
        else:
            last_run_days = 99
    except Exception:
        last_run_days = 0

    if score >= 7.5:
        if last_run_days >= 5:
            return "RUN — easy 40–50min Z2, HR <149bpm. Body's recovered; just move."
        if ratio > 1.15:
            return "KETTLEBELL — load already elevated. Swings / goblet squats / Turkish get-ups, 30–35min."
        return "RUN — quality session: 35min easy then 10min at aerobic threshold (149–165bpm), or 4×5min efforts with 3min float."
    elif score >= 6:
        return "RUN — easy 35–45min Z2, HR <149bpm. Conversational pace, no heroics."
    elif score >= 4.5:
        return "KETTLEBELL or GOWOD — readiness moderate. If moving, 30min kettlebell (swings, goblet squats, core). Otherwise GOWOD mobility."
    elif score >= 3:
        return "GOWOD or ICE BATH — body asking for recovery. Mobility session or cold exposure, not a run."
    else:
        return "REST — readiness low. Sleep in, eat well, move only if it feels good."


def check_and_push_alerts():
    global alerts_fired_today
    alerts = []
    try:
        cl = supabase.table("polar_cardio_load").select("date,cardio_load_ratio,strain,tolerance").order("date", desc=True).limit(1).execute()
        if cl.data:
            ratio = cl.data[0].get("cardio_load_ratio")
            if ratio and float(ratio) > 1.3 and "overreaching_alert" not in alerts_fired_today:
                alerts_fired_today.add("overreaching_alert")
                alerts.append(f"🔴 *OVERREACHING ALERT*\nCardio load ratio: {float(ratio):.2f} (threshold: 1.30)\nStrain {cl.data[0].get('strain','?')} vs Tolerance {cl.data[0].get('tolerance','?')}\nMandatory easy day or rest. No quality sessions until ratio drops below 1.1.")
            if ratio and float(ratio) < 0.7 and "detraining_alert" not in alerts_fired_today:
                five_days_ago = (datetime.now(timezone.utc) - timedelta(days=5)).strftime("%Y-%m-%d")
                recent = supabase.table("polar_exercises").select("date").gte("date", five_days_ago).limit(1).execute()
                if not recent.data:
                    alerts_fired_today.add("detraining_alert")
                    alerts.append(f"⬇️ *DETRAINING RISK*\nNo sessions in 5+ days. Load ratio: {float(ratio):.2f}\nEven 20–30min easy keeps the engine ticking.")
    except Exception as e:
        log.error(f"Alert check cardio load: {e}")

    try:
        if "elevated_hr_alert" not in alerts_fired_today:
            chr_data = supabase.table("polar_continuous_hr").select("date,min_hr").order("date", desc=True).limit(3).execute()
            if chr_data.data and len(chr_data.data) >= 3:
                elevated = [r for r in chr_data.data if r.get("min_hr") and float(r["min_hr"]) > RESTING_HR_BASELINE + 5]
                if len(elevated) >= 3:
                    alerts_fired_today.add("elevated_hr_alert")
                    avg_hr = round(sum(float(r["min_hr"]) for r in elevated) / len(elevated), 1)
                    alerts.append(f"❤️ *ELEVATED RESTING HR — 3 DAYS*\nAvg resting HR: {avg_hr}bpm (baseline: {RESTING_HR_BASELINE}bpm)\nSystemic fatigue signal. Prioritise sleep and reduce load.")
    except Exception as e:
        log.error(f"Alert check HR: {e}")

    try:
        if "hrv_decline_alert" not in alerts_fired_today:
            hrv_data = supabase.table("polar_hrv").select("date,hrv_avg").order("date", desc=True).limit(14).execute()
            if hrv_data.data and len(hrv_data.data) >= 8:
                this_w = [r["hrv_avg"] for r in hrv_data.data[:7]  if r.get("hrv_avg")]
                last_w = [r["hrv_avg"] for r in hrv_data.data[7:14] if r.get("hrv_avg")]
                if this_w and last_w:
                    this_avg = sum(this_w) / len(this_w)
                    last_avg = sum(last_w) / len(last_w)
                    pct      = (this_avg - last_avg) / last_avg if last_avg else 0
                    if pct < -0.10:
                        alerts_fired_today.add("hrv_decline_alert")
                        alerts.append(f"📉 *HRV DECLINING*\nThis week: {this_avg:.1f} vs last week: {last_avg:.1f} ({pct*100:.1f}%)\nRecovery debt building. Reduce intensity and increase sleep.")
    except Exception as e:
        log.error(f"Alert check HRV: {e}")

    try:
        if "sleepwise_poor_alert" not in alerts_fired_today:
            sw = supabase.table("polar_sleepwise").select("date,grade,grade_classification").order("date", desc=True).limit(1).execute()
            if sw.data and sw.data[0].get("grade") is not None:
                grade     = float(sw.data[0]["grade"])
                sw_date   = sw.data[0].get("date", "")
                today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                if grade < 5 and sw_date == today_str:
                    alerts_fired_today.add("sleepwise_poor_alert")
                    gc = (sw.data[0].get("grade_classification") or "").replace("GRADE_CLASSIFICATION_", "").replace("_", " ").title()
                    alerts.append(f"🧠 *POOR SLEEPWISE GRADE*\nToday's alertness: {grade}/10 ({gc})\nDowngrade today's session — easy run or rest.")
    except Exception as e:
        log.error(f"Alert check SleepWise: {e}")

    for alert in alerts:
        try:
            bot.send_message(YOUR_TELEGRAM_ID, alert, parse_mode="Markdown")
            time.sleep(1)
        except Exception as e:
            log.error(f"Alert send error: {e}")
    return len(alerts)


def format_status_dashboard() -> str:
    readiness  = compute_readiness_score()
    session    = recommend_session(readiness)
    score      = readiness["score"]
    rd         = readiness["raw_data"]
    comp       = readiness["components"]
    race_str   = days_to_next_race()
    sw_grade   = rd.get("sw_grade", "?")
    sw_emoji   = grade_emoji(sw_grade) if sw_grade != "?" else "⚪"
    sw_score   = round(comp.get("sleepwise", 0.6) * 10, 1)
    ratio      = rd.get("load_ratio", "?")
    status_str = (rd.get("load_status") or "").replace("_", " ").title()
    cl_emoji   = load_emoji(rd.get("load_status", ""))
    cl_score   = round(comp.get("cardio_load", 0.6) * 10, 1)
    avg_rhr    = rd.get("avg_resting_hr", "?")
    hr_emoji   = "🟢" if comp.get("resting_hr", 0.6) >= 0.8 else "🟡" if comp.get("resting_hr", 0.6) >= 0.6 else "🔴"
    hr_score   = round(comp.get("resting_hr", 0.6) * 10, 1)
    hrv_this   = rd.get("hrv_this_week", "?")
    hrv_last   = rd.get("hrv_last_week", "?")
    hrv_emoji  = "🟢" if comp.get("hrv", 0.6) >= 0.8 else "🟡" if comp.get("hrv", 0.6) >= 0.6 else "🔴"
    hrv_score  = round(comp.get("hrv", 0.6) * 10, 1)
    lines = [
        f"{readiness_emoji(score)} *Readiness: {score}/10* — _{readiness['label']}_", "",
        f"{sw_emoji} 🧠 SleepWise {sw_grade}/10 · {sw_score}/10 _(30%)_",
        f"{cl_emoji} 🔥 Load ratio {ratio} · {status_str} · {cl_score}/10 _(30%)_",
        f"{hr_emoji} ❤️ Resting HR {avg_rhr}bpm · {hr_score}/10 _(20%)_",
        f"{hrv_emoji} 📉 HRV {hrv_this} vs {hrv_last}wk · {hrv_score}/10 _(20%)_",
        "", f"🎯 *{race_str}*",
        f"💡 _{session}_",
    ]
    return "\n".join(lines)
# ── FIT FILE PARSING ───────────────────────────────────────────────────────

_FIT_INTENSITY = {
    0: "Active", 1: "Active", 2: "Rest", 3: "Warmup", 4: "Cooldown", 5: "Work", 28: "Rest",
    "active": "Active", "rest": "Rest", "warmup": "Warmup",
    "cool_down": "Cooldown", "interval": "Work", "recovery": "Rest",
}
_STRUCTURED_INTENSITIES = {2, 3, 4, 5, 28, "rest", "warmup", "cool_down", "interval", "recovery"}

def _lap_to_phase(data: dict, i: int, n: int) -> dict:
    dur_s     = sf(data.get("total_elapsed_time") or data.get("total_timer_time"))
    dist_m    = sf(data.get("total_distance"))
    avg_speed = sf(data.get("avg_speed") or data.get("enhanced_avg_speed"))
    max_speed = sf(data.get("max_speed") or data.get("enhanced_max_speed"))
    pace_s    = (1000 / avg_speed) if avg_speed and avg_speed > 0 else ((dur_s / (dist_m / 1000)) if dur_s and dist_m and dist_m > 0 else None)
    max_pace_s = (1000 / max_speed) if max_speed and max_speed > 0 else None
    # Classify by intensity field if present, else by position + duration heuristic
    intensity = data.get("intensity")
    if intensity in _FIT_INTENSITY:
        phase_type = _FIT_INTENSITY[intensity]
    elif i == 0 and (dur_s or 0) > 400:
        phase_type = "Warmup"
    elif (dur_s or 0) <= 220 or (dist_m or 0) <= 450:
        phase_type = "Rest"  # check duration before assuming last-lap = Cooldown
    elif i == n - 1:
        phase_type = "Cooldown"
    else:
        phase_type = "Work"
    return {
        "phase_num": i + 1, "phase_type": phase_type,
        "duration_s": si(dur_s), "distance_m": sf(dist_m),
        "avg_hr": si(data.get("avg_heart_rate")), "max_hr": si(data.get("max_heart_rate")),
        "avg_power": si(data.get("avg_power")), "max_power": si(data.get("max_power")),
        "avg_pace_s": sf(pace_s), "max_pace_s": sf(max_pace_s),
    }

def parse_fit_phases(fit_bytes: bytes, exercise_id: str, session_date: str) -> list:
    """Return structured phase list for Polar Favourites sessions, else [].
    Polar never encodes intensity in FIT laps, so we detect by distance variance:
    auto-km-laps are all ~1000m; structured sessions have wildly mixed distances."""
    if not fitparse: return []
    try:
        fitfile  = fitparse.FitFile(io.BytesIO(fit_bytes))
        raw_laps = [{d.name: d.value for d in r} for r in fitfile.get_messages("lap")]
        if len(raw_laps) < 3: return []

        # Try intensity field first (future-proof if Polar ever encodes it)
        if any(l.get("intensity") in _STRUCTURED_INTENSITIES for l in raw_laps):
            n = len(raw_laps)
            return [_lap_to_phase(l, i, n) for i, l in enumerate(raw_laps)]

        # Polar Favourites interval laps use a non-auto trigger (manual/fitness_equipment/etc.)
        # Auto-km laps use 'distance' or 'time'; strip those out first
        AUTO_TRIGGERS = {'distance', 'time', 'session_end', None}
        phase_laps = [l for l in raw_laps if l.get("lap_trigger") not in AUTO_TRIGGERS]
        if len(phase_laps) >= 2:
            n = len(phase_laps)
            return [_lap_to_phase(l, i, n) for i, l in enumerate(phase_laps)]

        # Distance-variance detection: auto-laps are all ~1000m; phases are mixed
        dists = [l.get("total_distance") or 0 for l in raw_laps[:-1]]  # ignore partial last lap
        if not dists: return []
        mean_d = sum(dists) / len(dists)
        # All complete laps within 10% of 1000m → regular auto-lap run
        if all(abs(d - 1000) < 100 for d in dists): return []
        # Coefficient of variation < 25% → too uniform to be structured
        cv = (sum((d - mean_d)**2 for d in dists) / len(dists))**0.5 / (mean_d or 1)
        if cv < 0.25: return []

        n = len(raw_laps)
        return [_lap_to_phase(l, i, n) for i, l in enumerate(raw_laps)]
    except Exception as e:
        log.error(f"FIT phases parse {exercise_id}: {e}")
        return []

def _format_phases_text(phases_json_str) -> str:
    if not phases_json_str: return ""
    try:
        phases = json.loads(phases_json_str) if isinstance(phases_json_str, str) else phases_json_str
        if not phases: return ""
        lines = ["STRUCTURED PHASES:"]
        for p in phases:
            dur_s  = p.get("duration_s") or 0
            dist_km = round((p.get("distance_m") or 0) / 1000, 2)
            avg_pace = seconds_to_pace(p.get("avg_pace_s")) if p.get("avg_pace_s") else "N/A"
            power_str = f" | {p.get('avg_power','?')}W" if p.get("avg_power") else ""
            lines.append(f"  {p['phase_num']}. {p['phase_type']:9s} {dur_s//60}:{dur_s%60:02d} | {dist_km:.2f}km | HR {p.get('avg_hr','?')}/{p.get('max_hr','?')} | {avg_pace}/km{power_str}")
        return "\n".join(lines)
    except Exception as e:
        log.error(f"Format phases: {e}")
        return ""

def parse_fit_laps(fit_bytes: bytes, exercise_id: str, session_date: str, total_distance_m: float = None) -> list:
    if not fitparse: return []
    try:
        fitfile       = fitparse.FitFile(io.BytesIO(fit_bytes))
        split_rows    = []
        lap_num       = 0
        expected_laps = int((total_distance_m or 0) / 1000) if total_distance_m else None
        for record in fitfile.get_messages("lap"):
            data = {d.name: d.value for d in record}
            if expected_laps is not None and lap_num >= expected_laps: continue
            lap_dur   = sf(data.get("total_elapsed_time") or data.get("total_timer_time"))
            dist_m    = sf(data.get("total_distance"))
            pace_s    = None
            avg_speed = sf(data.get("avg_speed") or data.get("enhanced_avg_speed"))
            if avg_speed and avg_speed > 0: pace_s = 1000 / avg_speed
            elif lap_dur and dist_m and dist_m > 0: pace_s = lap_dur / (dist_m / 1000)
            hr_avg          = si(data.get("avg_heart_rate"))
            hr_max          = si(data.get("max_heart_rate"))
            power_avg       = si(data.get("avg_power"))
            power_max       = si(data.get("max_power"))
            cadence_raw     = sf(data.get("avg_running_cadence") or data.get("avg_cadence"))
            cadence_max_raw = sf(data.get("max_running_cadence") or data.get("max_cadence"))
            cadence_avg     = si(cadence_raw * 2)     if cadence_raw     else None
            cadence_max     = si(cadence_max_raw * 2) if cadence_max_raw else None
            split_rows.append({
                "exercise_id": exercise_id, "session_date": session_date,
                "lap_number": lap_num, "km_number": lap_num + 1,
                "duration_seconds": lap_dur, "split_time_seconds": sf(data.get("total_elapsed_time")),
                "distance_m": dist_m, "pace_min_per_km": sf(pace_s / 60) if pace_s else None,
                "pace_display": seconds_to_pace(pace_s) if pace_s else "N/A",
                "hr_avg": hr_avg, "hr_max": hr_max, "power_avg": power_avg, "power_max": power_max,
                "cadence_avg": cadence_avg, "cadence_max": cadence_max, "ascent_m": None, "descent_m": None,
            })
            lap_num += 1
        return split_rows
    except Exception as e:
        log.error(f"FIT parse error {exercise_id}: {e}")
        return []

def fetch_fit_and_parse(exercise_id: str, session_date: str, total_distance_m: float = None) -> list:
    try:
        r = requests.get(f"{POLAR_BASE}/exercises/{exercise_id}/fit", headers={"Authorization": f"Bearer {POLAR_ACCESS_TOKEN}", "Accept": "application/octet-stream"})
        if not r.ok: return []
        return parse_fit_laps(r.content, exercise_id, session_date, total_distance_m)
    except Exception as e:
        log.error(f"FIT fetch error {exercise_id}: {e}")
        return []

def fetch_fit_all(exercise_id: str, session_date: str, total_distance_m: float = None) -> tuple:
    """Returns (split_rows, phases). For structured sessions, split_rows is [] and phases is populated."""
    try:
        r = requests.get(f"{POLAR_BASE}/exercises/{exercise_id}/fit", headers={"Authorization": f"Bearer {POLAR_ACCESS_TOKEN}", "Accept": "application/octet-stream"})
        if not r.ok: return [], []
        fit_bytes = r.content
        phases = parse_fit_phases(fit_bytes, exercise_id, session_date)
        if phases:
            return [], phases
        return parse_fit_laps(fit_bytes, exercise_id, session_date, total_distance_m), []
    except Exception as e:
        log.error(f"FIT fetch all error {exercise_id}: {e}")
        return [], []

# ── FORMATTING ─────────────────────────────────────────────────────────────

def format_run_list(runs: list) -> str:
    if not runs: return "No runs found."
    lines = [f"🏃 *Last {len(runs)} Runs*\n"]
    for r in runs:
        dist_km  = (r.get("distance_meters") or 0) / 1000
        dur_s    = r.get("duration_seconds") or 0
        pace_s   = dur_s / dist_km if dist_km else 0
        load     = r.get("training_load")
        load_str = f"  🔥 {load:.0f}" if load else ""
        source   = " ✏️" if r.get("source") == "manual" else ""
        pwr_str  = f"{r.get('avg_power')}W" if r.get("avg_power") else "?"
        cad_str  = f"{r.get('avg_cadence')}spm" if r.get("avg_cadence") else "?"
        lines.append(f"{sport_emoji(r.get('sport',''))} *{fmt_date(r['date'])}*{source}  •  {dist_km:.1f}km  •  {int(dur_s//60)}min\n   💨 {seconds_to_pace(pace_s)}  ❤️ {r.get('avg_heart_rate','?')}/{r.get('max_heart_rate','?')}  ⚡ {pwr_str}  👟 {cad_str}{load_str}")
    return "\n".join(lines)

def format_splits_table(splits: list, header: str) -> str:
    if not splits: return "No splits found."
    lines = [f"📊 *{header}*\n", "`KM  │ Pace     │ HR      │  Power │ Cad`", "`────┼──────────┼─────────┼────────┼────`"]
    for s in splits:
        km    = str(s.get("km_number", "?")).rjust(2)
        pace  = (s.get("pace_display") or "N/A").ljust(8)
        hr    = f"{s.get('hr_avg','?')}/{s.get('hr_max','?')}".ljust(7)
        power = str(s.get("power_avg") or "?").rjust(4) + "W"
        cad   = str(s.get("cadence_avg") or "?").rjust(3)
        lines.append(f"`{km}  │ {pace} │ {hr} │ {power:>6} │ {cad}`")
    return "\n".join(lines)

def format_recovery_dashboard(sleep_data: list, hrv_data: list) -> str:
    lines = ["💤 *Recovery*\n"]
    if hrv_data:
        h = hrv_data[0]
        hrv_avg  = h.get('hrv_avg')  or '—'
        hrv_rms  = h.get('hrv_rmssd') or '—'
        ans      = h.get('ans_charge') or '—'
        lines.append(f"{recharge_emoji(h.get('recharge_status',''))} *Recharge {h['date']}*\nANS {ans} · HRV {hrv_avg} · RMSSD {hrv_rms}\n")
    if sleep_data:
        lines.append("😴 *Sleep — last 7 nights*\n")
        for s in sleep_data:
            total_s = s.get("total_sleep_seconds") or 0
            score   = s.get("sleep_score") or 0
            hrs     = total_s // 3600
            mins    = (total_s % 3600) // 60
            rem_m   = (s.get("rem_seconds") or 0) // 60
            deep_m  = (s.get("deep_sleep_seconds") or 0) // 60
            hrv_val = s.get("avg_hrv") or '—'
            filled  = int(score / 10)
            bar     = "█" * filled + "░" * (10 - filled)
            sg      = "🟢" if score >= 70 else "🟡" if score >= 50 else "🔴"
            lines.append(f"{sg} *{s['date']}*  {hrs}h{mins:02d}m  Score {score:.0f}  HRV {hrv_val}\n{bar}  REM {rem_m}m · Deep {deep_m}m")
    return "\n".join(lines)

def format_hr_dashboard(hr_data: list) -> str:
    if not hr_data: return "No continuous HR data."
    lines = ["❤️ *Continuous HR*\n"]
    for h in hr_data:
        avg = h.get('avg_hr','?')
        rhr = h.get('min_hr','?')
        hi  = h.get('max_hr','?')
        flag = "🔴" if isinstance(rhr, (int,float)) and rhr > RESTING_HR_BASELINE + 5 else "🟢"
        lines.append(f"{flag} *{h['date']}* · ❤️ {avg} · ↓{rhr} · ↑{hi}bpm")
    return "\n".join(lines)

def format_cardio_load_dashboard(load_data: list) -> str:
    if not load_data: return "No cardio load data."
    lines = ["🔥 *Cardio Load*\n"]
    for c in load_data:
        status = (c.get("cardio_load_status") or "").replace("_", " ").title()
        strain = c.get("strain");  tol = c.get("tolerance");  ratio = c.get("cardio_load_ratio")
        s_str  = f" · 💪 {strain:.0f}" if strain else ""
        t_str  = f" / {tol:.0f}"       if tol    else ""
        r_str  = f" · ×{ratio:.2f}"    if ratio  else ""
        lines.append(f"{load_emoji(c.get('cardio_load_status',''))} *{c['date']}* {status}{s_str}{t_str}{r_str}")
    return "\n".join(lines)

def format_sleepwise_dashboard(sw_data: list) -> str:
    if not sw_data: return "No SleepWise data."
    lines = ["🧠 *SleepWise*\n"]
    for s in sw_data:
        grade   = s.get("grade")
        gc      = (s.get("grade_classification") or "").replace("GRADE_CLASSIFICATION_", "").replace("_"," ").title()
        inertia = (s.get("sleep_inertia") or "").replace("SLEEP_INERTIA_","").replace("_"," ").title()
        bed_str = f" · 🛏 {s.get('circadian_bedtime_start','')}–{s.get('circadian_bedtime_end','')}" if s.get("circadian_bedtime_start") else ""
        lines.append(f"{grade_emoji(grade)} *{s['date']}* {grade or '?'}/10 · {gc} · 💤 {inertia}{bed_str}")
    return "\n".join(lines)

def format_goals(goals: list) -> str:
    if not goals: return "No goals set. Add one with:\n`goal: Cheltenham Half, 21 Sep 2026, 21.1km, sub 2:00`"
    lines = ["🎯 *Goals & Target Races*\n"]
    for g in goals:
        days_to = ""
        if g.get("race_date"):
            try:
                d       = datetime.strptime(g["race_date"], "%Y-%m-%d").date()
                diff    = (d - datetime.now().date()).days
                days_to = f"  •  {diff}d away" if diff > 0 else "  •  PAST"
            except: pass
        lines.append(f"{'⭐' if g.get('priority')==1 else '🔹'} *{g.get('race_name','?')}*\n   📅 {g.get('race_date','?')}{days_to}\n   📏 {g.get('distance_km','?')}km  •  🎯 {g.get('target_time','?')}\n   {g.get('notes','') or ''}")
    return "\n".join(lines)

def format_new_run_notification(ex: dict, exercise_id: str, splits_count: int) -> str:
    try:
        sport    = ex.get("sport", "RUN")
        is_run   = sport in RUNNING_SPORTS
        dur_s    = parse_pt_seconds(ex.get("duration", "")) or (ex.get("duration_seconds") or 0)
        hr       = ex.get("heart_rate", {}) or {}
        avg_hr   = hr.get("average") or hr.get("avg") or ex.get("avg_heart_rate", "?")
        max_hr   = hr.get("maximum") or hr.get("max") or ex.get("max_heart_rate", "?")
        load     = ex.get("training_load") or ex.get("training_load_pro", {}).get("cardio-load", "?")

        # Check if today's plan names this session — only use label if plan not yet completed
        # by a different exercise (prevents ice bath / short recovery from inheriting KB label)
        today_str  = (ex.get("start_time") or ex.get("date") or "")[:10]
        plan_entry = _get_today_plan_entry(today_str) if today_str else None
        plan_already_done = plan_entry and plan_entry.get("completed") and plan_entry.get("completed_exercise_id") != exercise_id
        plan_label = plan_entry["session_label"] if (plan_entry and not plan_already_done) else None

        if is_run:
            dist_km = (ex.get("distance") or ex.get("distance_meters") or 0) / 1000
            pace_s  = dur_s / dist_km if dist_km else 0
            ascent  = sf(ex.get("ascent") or 0) or 0
            descent = sf(ex.get("descent") or 0) or 0
            title   = plan_label or f"New {sport_display(sport)}"
            elev_str = f"  ⬆️ {ascent:.0f}m ⬇️ {descent:.0f}m" if ascent and ascent > 5 else ""
            lines   = [
                f"{sport_emoji(sport)} *{title} Synced!*\n",
                f"📅 {fmt_date(today_str)}  •  {dist_km:.2f}km  •  {int(dur_s//60)}min",
                f"💨 {seconds_to_pace(pace_s)}  ❤️ {avg_hr}/{max_hr}bpm",
                f"🔥 Load {load}{elev_str}",
            ]
            # Try phases from DB; fall back to km splits
            phases_json = None
            try:
                ph = supabase.table("polar_exercises").select("phases_json").eq("polar_exercise_id", exercise_id).limit(1).execute().data
                if ph: phases_json = ph[0].get("phases_json")
            except Exception: pass
            phases = json.loads(phases_json) if isinstance(phases_json, str) else (phases_json or [])
            if phases:
                lines.append(f"\n📊 {len(phases)} phases:")
                lines.append("`Phase     │  Time  │  Dist  │  HR  │ Pace`")
                for p in phases:
                    dur_p  = p.get("duration_s") or 0
                    dist_p = (p.get("distance_m") or 0) / 1000
                    pace_p = seconds_to_pace(p.get("avg_pace_s")) if p.get("avg_pace_s") else "N/A"
                    lines.append(f"`{p['phase_type']:9s} │ {dur_p//60:02d}:{dur_p%60:02d} │ {dist_p:.2f}km │ {str(p.get('avg_hr','?')).rjust(3)} │ {pace_p}`")
            elif splits_count > 0:
                split_data = supabase.table("polar_km_splits").select("km_number,pace_display,hr_avg,power_avg,cadence_avg").eq("exercise_id", exercise_id).order("lap_number").limit(5).execute()
                if split_data.data:
                    lines.append(f"\n📊 {splits_count} km splits saved")
                    lines.append("\n*First splits:*")
                    lines.append("`KM  │ Pace     │  HR │ Power │ Cad`")
                    for s in split_data.data:
                        lines.append(f"`{str(s['km_number']).rjust(2)}  │ {(s.get('pace_display') or 'N/A').ljust(8)} │ {str(s.get('hr_avg') or '?').rjust(3)} │ {str(s.get('power_avg') or '?').rjust(4)}W │ {str(s.get('cadence_avg') or '?').rjust(3)}`")
        else:
            sport_title = sport_display(sport, plan_label)
            lines = [
                f"{sport_emoji(sport)} *{sport_title} Synced!*\n",
                f"📅 {fmt_date(today_str)}  •  {int(dur_s//60)}min",
                f"❤️ {avg_hr}/{max_hr}bpm  •  🔥 Load {load}",
            ]
            if plan_label:
                lines.append(f"📅 Plan: ✅ {plan_label}")

        return "\n".join(lines)
    except Exception as e:
        log.error(f"Format notification error: {e}")
        return "✅ New session synced"

# ── WRITE TO SUPABASE ──────────────────────────────────────────────────────

def save_coaching_note(topic: str, summary: str, full_response: str):
    try:
        supabase.table("coaching_notes").insert({"date": datetime.now().strftime("%Y-%m-%d"), "topic": topic[:200], "summary": summary[:500], "full_response": full_response[:5000]}).execute()
    except Exception as e:
        log.error(f"Save coaching note error: {e}")

def save_goal(text: str) -> str:
    try:
        text  = re.sub(r"^(goal|race|target)\s*[:：]\s*", "", text.strip(), flags=re.IGNORECASE)
        parts = [p.strip() for p in text.split(",")]
        if len(parts) < 2: return "Format: `goal: Cheltenham Half, 21 Sep 2026, 21.1km, sub 2:00`"
        race_name = parts[0]; race_date = None; distance_km = None; target_time = None; notes = None
        for p in parts[1:]:
            date_match = re.search(r"(\d{1,2}\s+\w+\s+\d{4}|\d{4}-\d{2}-\d{2})", p)
            if date_match and not race_date:
                try: race_date = datetime.strptime(date_match.group(1), "%d %b %Y").strftime("%Y-%m-%d")
                except:
                    try: race_date = datetime.strptime(date_match.group(1), "%Y-%m-%d").strftime("%Y-%m-%d")
                    except: pass
                continue
            dist_match = re.search(r"([\d.]+)\s*km", p, re.IGNORECASE)
            if dist_match and not distance_km: distance_km = float(dist_match.group(1)); continue
            if re.search(r"(sub|under|target|<|goal)?\s*\d+[:h]\d+", p, re.IGNORECASE) and not target_time: target_time = p.strip(); continue
            notes = p.strip()
        supabase.table("goals").insert({"race_name": race_name, "race_date": race_date, "distance_km": distance_km, "target_time": target_time, "notes": notes, "priority": 1, "active": True}).execute()
        return f"🎯 *Goal saved!*\n\n*{race_name}*\n📅 {race_date or 'date TBC'}  •  📏 {distance_km or '?'}km\n🎯 {target_time or 'time TBC'}"
    except Exception as e:
        log.error(f"Save goal error: {e}")
        return f"Error saving goal: {e}"

def save_manual_run(text: str) -> str:
    raw_json = None
    try:
        raw   = re.sub(r"^(save\s+run|log\s+run|manual\s+run|run\s+log)\s*[:：]\s*", "", text.strip(), flags=re.IGNORECASE)
        today = datetime.now().strftime("%Y-%m-%d")
        parse_resp = claude.messages.create(
            model="claude-sonnet-4-6", max_tokens=1000,
            system="You are a precise data parser for running data. Extract all fields and return ONLY a valid JSON object. No markdown, no backticks, no explanation. All string values must use double quotes. Use null for missing fields. All numeric values must be plain numbers.\n\nRequired fields: date (YYYY-MM-DD), sport (RUNNING/TRAIL_RUNNING/TREADMILL_RUNNING), distance_meters, duration_seconds, avg_heart_rate, max_heart_rate, avg_power, max_power, avg_cadence, max_cadence, ascent, descent, calories, training_load, muscle_load, notes, splits (array).\n\nEach split: km_number, duration_seconds, split_time_seconds, distance_m, hr_avg, hr_max, power_avg, power_max, cadence_avg, cadence_max, pace_display (MM:SS/km).",
            messages=[{"role": "user", "content": f"Today is {today}. Parse this run:\n\n{raw}"}]
        )
        raw_json = re.sub(r"^```[a-zA-Z]*\s*", "", parse_resp.content[0].text.strip(), flags=re.MULTILINE)
        raw_json = re.sub(r"```\s*$", "", raw_json, flags=re.MULTILINE).strip()
        fields   = json.loads(raw_json)
        ex_id    = f"manual-{datetime.now().strftime('%Y%m%d%H%M%S')}"
        run_date = fields.get("date") or today
        dur_s    = fields.get("duration_seconds") or 0
        dist_m   = fields.get("distance_meters") or 0
        pace_s   = dur_s / (dist_m / 1000) if dist_m else 0
        sport    = fields.get("sport") or "RUNNING"
        supabase.table("polar_exercises").upsert({
            "polar_exercise_id": ex_id, "date": f"{run_date}T00:00:00+00:00", "sport": sport,
            "duration_seconds": si(dur_s), "distance_meters": sf(dist_m),
            "avg_heart_rate": si(fields.get("avg_heart_rate")), "max_heart_rate": si(fields.get("max_heart_rate")),
            "avg_power": si(fields.get("avg_power")), "max_power": si(fields.get("max_power")),
            "avg_cadence": si(fields.get("avg_cadence")), "max_cadence": si(fields.get("max_cadence")),
            "ascent": sf(fields.get("ascent")), "descent": sf(fields.get("descent")),
            "calories": si(fields.get("calories")), "training_load": sf(fields.get("training_load")),
            "muscle_load": sf(fields.get("muscle_load")), "notes": fields.get("notes"), "source": "manual",
        }, on_conflict="polar_exercise_id").execute()
        split_rows = []
        for s in (fields.get("splits") or []):
            lap_dur = s.get("duration_seconds") or 0
            split_rows.append({
                "exercise_id": ex_id, "session_date": run_date,
                "lap_number": (s.get("km_number") or 1) - 1, "km_number": s.get("km_number") or 1,
                "duration_seconds": sf(lap_dur), "split_time_seconds": sf(s.get("split_time_seconds")),
                "distance_m": sf(s.get("distance_m") or 1000),
                "pace_min_per_km": sf(lap_dur / 60) if lap_dur else None,
                "pace_display": s.get("pace_display") or seconds_to_pace(lap_dur),
                "hr_avg": si(s.get("hr_avg")), "hr_max": si(s.get("hr_max")),
                "power_avg": si(s.get("power_avg")), "power_max": si(s.get("power_max")),
                "cadence_avg": si(s.get("cadence_avg")), "cadence_max": si(s.get("cadence_max")),
                "ascent_m": sf(s.get("ascent_m", 0)), "descent_m": sf(s.get("descent_m", 0)),
            })
        if split_rows:
            supabase.table("polar_km_splits").upsert(split_rows, on_conflict="exercise_id,lap_number").execute()
        dist_km = dist_m / 1000 if dist_m else 0
        lines   = [f"✏️ *Run saved!*\n", f"{sport_emoji(sport)} {sport_display(sport)}  •  {run_date}", f"📏 {dist_km:.2f}km  •  ⏱ {int(dur_s//60)}:{int(dur_s%60):02d}", f"💨 {seconds_to_pace(pace_s)}  ❤️ {fields.get('avg_heart_rate','?')}/{fields.get('max_heart_rate','?')}bpm", f"⚡ {fields.get('avg_power','?')}W  •  👟 {fields.get('avg_cadence','?')}spm", f"⬆️ {fields.get('ascent') or 0:.0f}m  •  🔥 Load {fields.get('training_load','?')}"]
        if split_rows:
            lines.append(f"\n📊 {len(split_rows)} km splits saved")
            lines.append("`KM  │ Pace     │ HR      │ Power │ Cad`")
            for s in split_rows:
                lines.append(f"`{str(s['km_number']).rjust(2)}  │ {(s.get('pace_display') or 'N/A').ljust(8)} │ {str(s.get('hr_avg','?')).ljust(3)}/{str(s.get('hr_max','?')).ljust(3)} │ {str(s.get('power_avg') or '?').rjust(4)}W │ {str(s.get('cadence_avg') or '?').rjust(3)}`")
        return "\n".join(lines)
    except json.JSONDecodeError as e:
        log.error(f"JSON decode error: {e}")
        return "Error parsing run data — check Railway logs."
    except Exception as e:
        log.error(f"Save manual run error: {e}")
        return f"Error saving run: {e}"

def save_wellness_checkin(text: str) -> str:
    try:
        text        = re.sub(r"^(check.?in|wellness|feeling|mood)\s*[:：]\s*", "", text.strip(), flags=re.IGNORECASE)
        weight_kg   = None; fatigue = None; sleep_score = None; mood = None
        m = re.search(r"([\d.]+)\s*kg", text, re.IGNORECASE)
        if m: weight_kg = float(m.group(1))
        m = re.search(r"fatigue\s+(\d+)(?:/10)?", text, re.IGNORECASE)
        if m: fatigue = int(m.group(1))
        m = re.search(r"sleep\s+(\d+)(?:/10)?", text, re.IGNORECASE)
        if m: sleep_score = int(m.group(1))
        m = re.search(r"mood\s+(\d+)(?:/10)?", text, re.IGNORECASE)
        if m: mood = int(m.group(1))
        supabase.table("wellness_checkins").insert({"date": datetime.now().strftime("%Y-%m-%d"), "weight_kg": weight_kg, "fatigue_score": fatigue, "sleep_score": sleep_score, "mood_score": mood, "notes": text[:500]}).execute()
        parts = ["✅ *Check-in saved!*\n"]
        if weight_kg:   parts.append(f"⚖️ {weight_kg}kg")
        if fatigue:     parts.append(f"😓 Fatigue: {fatigue}/10")
        if sleep_score: parts.append(f"😴 Sleep: {sleep_score}/10")
        if mood:        parts.append(f"😊 Mood: {mood}/10")
        return "\n".join(parts)
    except Exception as e:
        log.error(f"Save wellness error: {e}")
        return f"Error saving check-in: {e}"

# ── POLAR SYNC ─────────────────────────────────────────────────────────────

def save_exercise_from_api(ex_data: dict, exercise_id: str, split_rows: list, phases: list = None) -> int:
    try:
        sport       = ex_data.get("sport", "")
        hr          = ex_data.get("heart_rate", {}) or {}
        load        = ex_data.get("training_load_pro", {}) or {}
        zones       = ex_data.get("heart_rate_zones", []) or []
        start       = ex_data.get("start_time", "")
        dur_s       = parse_pt_seconds(ex_data.get("duration", ""))
        dist_m      = sf(ex_data.get("distance"))
        cadence_obj = ex_data.get("cadence", {}) or {}
        power_obj   = ex_data.get("power", {}) or {}
        avg_cadence = si(cadence_obj.get("avg") or ex_data.get("avg_cadence"))
        max_cadence = si(cadence_obj.get("max") or ex_data.get("max_cadence"))
        avg_power   = si(power_obj.get("avg")   or ex_data.get("avg_power"))
        max_power   = si(power_obj.get("max")   or ex_data.get("max_power"))
        if avg_cadence is None and split_rows:
            cad_vals = [s["cadence_avg"] for s in split_rows if s.get("cadence_avg")]
            if cad_vals: avg_cadence = si(sum(cad_vals) / len(cad_vals))
        if avg_power is None and split_rows:
            pwr_vals = [s["power_avg"] for s in split_rows if s.get("power_avg")]
            if pwr_vals: avg_power = si(sum(pwr_vals) / len(pwr_vals))
        hr_zones_parsed = [{"zone": z.get("index"), "lower": z.get("lower-limit"), "upper": z.get("upper-limit"), "seconds": parse_pt_seconds(z.get("in-zone", "PT0S"))} for z in zones]
        load_info   = ex_data.get("loadInformation") or {}
        cardio_load = sf(ex_data.get("training_load") or load.get("cardio-load") or load_info.get("cardioLoad"))
        muscle_load = sf(load.get("muscle-load") or load_info.get("muscleLoad"))
        supabase.table("polar_exercises").upsert({
            "polar_exercise_id": exercise_id, "date": start, "sport": sport,
            "duration_seconds": si(dur_s), "distance_meters": dist_m, "calories": si(ex_data.get("calories")),
            "avg_heart_rate": si(hr.get("average")), "max_heart_rate": si(hr.get("maximum")),
            "avg_cadence": avg_cadence, "max_cadence": max_cadence, "avg_power": avg_power, "max_power": max_power,
            "training_load": cardio_load, "muscle_load": muscle_load,
            "ascent": sf(ex_data.get("ascent")), "descent": sf(ex_data.get("descent")),
            "hr_zones": json.dumps(hr_zones_parsed), "raw_json": json.dumps(ex_data), "source": "polar",
            "phases_json": json.dumps(phases) if phases else None,
        }, on_conflict="polar_exercise_id").execute()
        if split_rows:
            supabase.table("polar_km_splits").upsert(split_rows, on_conflict="exercise_id,lap_number").execute()
        return len(split_rows)
    except Exception as e:
        log.error(f"Save exercise error {exercise_id}: {e}")
        return 0

def sync_new_polar_exercises() -> list:
    try:
        r = requests.get(f"{POLAR_BASE}/exercises", headers=polar_headers())
        if r.status_code == 204 or not r.ok: return []
        exercises = r.json()
        if not isinstance(exercises, list): exercises = exercises.get("exercises", [])
        new_exercises = []
        for ex in exercises:
            ex_id = str(ex.get("id", ""))
            if not ex_id or ex.get("sport", "") not in ALLOWED_SPORTS: continue
            existing = supabase.table("polar_exercises").select("polar_exercise_id").eq("polar_exercise_id", ex_id).limit(1).execute()
            if existing.data: continue
            detail_r = requests.get(f"{POLAR_BASE}/exercises/{ex_id}?zones=true", headers=polar_headers())
            if not detail_r.ok: continue
            ex_data    = detail_r.json()
            dist_m     = sf(ex_data.get("distance"))
            split_rows, phases = fetch_fit_all(ex_id, ex_data.get("start_time", "")[:10], dist_m)
            splits      = save_exercise_from_api(ex_data, ex_id, split_rows, phases)
            session_date = ex_data.get("start_time", "")[:10]
            if session_date:
                _mark_plan_complete(session_date, ex_id)
            new_exercises.append({"id": ex_id, "data": ex_data, "splits": splits})
        return new_exercises
    except Exception as e:
        log.error(f"Exercises sync error: {e}")
        return []

def sync_sleep() -> int:
    try:
        r = requests.get(f"{POLAR_BASE}/users/sleep", headers=polar_headers())
        if r.status_code == 204 or not r.ok: return 0
        data   = r.json()
        nights = data.get("nights", data if isinstance(data, list) else [data])
        count  = 0
        for s in nights:
            date = (s.get("date") or s.get("night", ""))[:10]
            if not date: continue
            light = s.get("light_sleep") or 0
            deep  = s.get("deep_sleep")  or 0
            rem   = s.get("rem_sleep")   or 0
            supabase.table("polar_sleep").upsert({
                "date":                date,
                "total_sleep_seconds": si(light + deep + rem) or None,
                "sleep_score":         sf(s.get("sleep_score")),
                "rem_seconds":         si(rem),
                "light_sleep_seconds": si(light),
                "deep_sleep_seconds":  si(deep),
                "interruptions":       si(s.get("total_interruption_duration")),
                "avg_hrv":             sf(s.get("avg_hrv")),
                "raw_json":            json.dumps(s),
            }, on_conflict="date").execute()
            count += 1
        return count
    except Exception as e:
        log.error(f"Sleep sync error: {e}")
        return 0

def _recharge_status_label(status_int) -> str:
    mapping = {1: "POOR", 2: "LOW", 3: "MODERATE", 4: "GOOD", 5: "EXCELLENT"}
    if status_int is None: return None
    try: return mapping.get(int(status_int), str(status_int))
    except: return str(status_int)

def sync_nightly_recharge() -> int:
    try:
        r = requests.get(f"{POLAR_BASE}/users/nightly-recharge", headers=polar_headers())
        if r.status_code == 204 or not r.ok: return 0
        data   = r.json()
        nights = data.get("recharges", data if isinstance(data, list) else [data])
        count  = 0
        for h in nights:
            date = (h.get("date") or "")[:10]
            if not date: continue
            supabase.table("polar_hrv").upsert({
                "date":            date,
                "hrv_avg":         sf(h.get("heart_rate_variability_avg")),
                "hrv_rmssd":       sf(h.get("beat_to_beat_avg")),
                "ans_charge":      sf(h.get("ans_charge")),
                "sleep_charge":    si(h.get("ans_charge_status")),
                "recharge_status": _recharge_status_label(h.get("nightly_recharge_status")),
                "raw_json":        json.dumps(h),
            }, on_conflict="date").execute()
            count += 1
        return count
    except Exception as e:
        log.error(f"Recharge sync error: {e}")
        return 0

def sync_daily_activity() -> int:
    try:
        r = requests.get(f"{POLAR_BASE}/users/activities", headers=polar_headers())
        if r.status_code == 204 or not r.ok: return 0
        data       = r.json()
        activities = data if isinstance(data, list) else data.get("activities", [data])
        count      = 0
        for a in activities:
            date = (a.get("start_time") or a.get("date") or "")[:10]
            if not date: continue
            supabase.table("polar_daily_activity").upsert({
                "date":                date,
                "steps":               si(a.get("steps")),
                "calories_total":      sf(a.get("calories")),
                "active_calories":     sf(a.get("active_calories") or a.get("activeCalories")),
                "active_time_seconds": si(_parse_pt_to_seconds(a.get("active_duration") or 0)),
                "raw_json":            json.dumps(a),
            }, on_conflict="date").execute()
            count += 1
        return count
    except Exception as e:
        log.error(f"Activity sync error: {e}")
        return 0

def sync_continuous_hr() -> int:
    try:
        count = 0
        for delta in range(7):
            date = (datetime.now(timezone.utc) - timedelta(days=delta)).strftime("%Y-%m-%d")
            r    = requests.get(f"{POLAR_BASE}/users/continuous-heart-rate/{date}", headers=polar_headers())
            if r.status_code == 404 or not r.ok: continue
            data    = r.json()
            samples = data.get("heart_rate_samples", [])
            hr_vals = [s.get("heart_rate") for s in samples if s.get("heart_rate")]
            supabase.table("polar_continuous_hr").upsert({
                "date":     date,
                "avg_hr":   round(sum(hr_vals) / len(hr_vals)) if hr_vals else None,
                "min_hr":   min(hr_vals) if hr_vals else None,
                "max_hr":   max(hr_vals) if hr_vals else None,
                "raw_json": json.dumps(data),
            }, on_conflict="date").execute()
            count += 1
        return count
    except Exception as e:
        log.error(f"Continuous HR sync error: {e}")
        return 0

def sync_cardio_load() -> int:
    try:
        r = requests.get(f"{POLAR_BASE}/users/cardio-load/", headers=polar_headers())
        if r.status_code == 204 or not r.ok: return 0
        data    = r.json()
        entries = data if isinstance(data, list) else data.get("cardio_load", [data])
        count   = 0
        for c in entries:
            date_str = (c.get("date") or "")[:10]
            if not date_str: continue
            levels = c.get("cardio_load_level") or {}
            supabase.table("polar_cardio_load").upsert({
                "date":               date_str,
                "cardio_load":        sf(c.get("cardio_load")),
                "cardio_load_status": c.get("cardio_load_status"),
                "cardio_load_ratio":  sf(c.get("cardio_load_ratio")),
                "strain":             sf(c.get("strain")),
                "tolerance":          sf(c.get("tolerance")),
                "load_very_low":      sf(levels.get("very_low")),
                "load_low":           sf(levels.get("low")),
                "load_medium":        sf(levels.get("medium")),
                "load_high":          sf(levels.get("high")),
                "load_very_high":     sf(levels.get("very_high")),
                "raw_json":           json.dumps(c),
            }, on_conflict="date").execute()
            count += 1
        return count
    except Exception as e:
        log.error(f"Cardio load sync error: {e}")
        return 0



def sync_sleepwise() -> int:
    try:
        r = requests.get(f"{POLAR_BASE}/users/sleepwise/alertness", headers=polar_headers())
        if r.status_code == 204 or not r.ok: return 0
        data    = r.json()
        entries = data if isinstance(data, list) else data.get("alertness", [data])
        count   = 0
        for s in entries:
            period_start = s.get("period_start_time") or s.get("sleep_period_start_time") or ""
            date_str     = period_start[:10] if period_start else ""
            if not date_str: continue
            supabase.table("polar_sleepwise").upsert({
                "date":                    date_str,
                "grade":                   sf(s.get("grade")),
                "grade_classification":    s.get("grade_classification"),
                "sleep_inertia":           s.get("sleep_inertia"),
                "sleep_type":              s.get("sleep_type"),
                "period_start_time":       s.get("period_start_time"),
                "period_end_time":         s.get("period_end_time"),
                "sleep_period_start_time": s.get("sleep_period_start_time"),
                "sleep_period_end_time":   s.get("sleep_period_end_time"),
                "raw_json":                json.dumps(s),
            }, on_conflict="date").execute()
            count += 1
        r2 = requests.get(f"{POLAR_BASE}/users/sleepwise/circadian-bedtime", headers=polar_headers())
        if r2.ok:
            cb      = r2.json()
            today   = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            start_t = cb.get("start") or cb.get("bedtime_start") or cb.get("circadian_start")
            end_t   = cb.get("end")   or cb.get("bedtime_end")   or cb.get("circadian_end")
            if start_t or end_t:
                supabase.table("polar_sleepwise").upsert({"date": today, "circadian_bedtime_start": str(start_t) if start_t else None, "circadian_bedtime_end": str(end_t) if end_t else None}, on_conflict="date").execute()
        return count
    except Exception as e:
        log.error(f"SleepWise sync error: {e}")
        return 0

# ── CONTEXT FOR CLAUDE ─────────────────────────────────────────────────────

def build_training_context(run_limit: int = 10, sleep_days: int = 7) -> str:
    try:
        parts = []
        goals = supabase.table("goals").select("race_name,race_date,distance_km,target_time,priority,notes").eq("active", True).order("race_date").execute()
        if goals.data:
            parts.append("=== GOALS & TARGET RACES ===")
            for g in goals.data:
                try:
                    d        = datetime.strptime(g["race_date"], "%Y-%m-%d").date()
                    days_str = f" ({(d - datetime.now().date()).days} days away)"
                except: days_str = ""
                parts.append(f"  {g.get('race_name')} | {g.get('race_date')}{days_str} | {g.get('distance_km')}km | Target: {g.get('target_time')} | {'A-race' if g.get('priority')==1 else 'B-race'}")

        wellness = supabase.table("wellness_checkins").select("date,weight_kg,fatigue_score,sleep_score,mood_score,notes").order("date", desc=True).limit(7).execute()
        if wellness.data:
            parts.append("\n=== RECENT WELLNESS CHECK-INS ===")
            for w in wellness.data:
                parts.append(f"  {w['date']} | Weight: {w.get('weight_kg','?')}kg | Fatigue: {w.get('fatigue_score','?')}/10 | Sleep: {w.get('sleep_score','?')}/10 | Mood: {w.get('mood_score','?')}/10")

        notes = supabase.table("coaching_notes").select("date,topic,summary").order("date", desc=True).limit(15).execute()
        if notes.data:
            parts.append("\n=== RECENT COACHING NOTES ===")
            for n in notes.data:
                parts.append(f"  {n['date']} | {n.get('topic','?')} | {n.get('summary','')}")

        # ── Two-layer session history ──────────────────────────────────────────
        # Layer 1: last 21 days in full detail (exact recency labels)
        # Layer 2: weekly summaries for the prior 12 weeks (longitudinal pattern)
        now_dt     = datetime.now(timezone.utc)
        today_date = now_dt.date()
        detail_cutoff  = (now_dt - timedelta(days=21)).strftime("%Y-%m-%d")
        summary_cutoff = (now_dt - timedelta(days=21 + 84)).strftime("%Y-%m-%d")  # 12 weeks back

        def recency_label(date_str: str) -> str:
            try:
                d     = datetime.strptime(date_str[:10], "%Y-%m-%d").date()
                delta = (today_date - d).days
                day   = d.strftime("%A")
                if delta == 0: return f"TODAY ({day} {date_str[:10]})"
                if delta == 1: return f"YESTERDAY ({day} {date_str[:10]})"
                return f"{delta} days ago ({day} {date_str[:10]})"
            except Exception:
                return date_str[:10]

        recent_runs = supabase.table("polar_exercises").select(
            "polar_exercise_id,date,sport,distance_meters,duration_seconds,avg_heart_rate,max_heart_rate,avg_power,avg_cadence,training_load,ascent,descent,source"
        ).gte("date", detail_cutoff).order("date", desc=True).execute()

        if recent_runs.data:
            parts.append(f"\n=== SESSIONS — LAST 21 DAYS (most-recent first) ===")
            for r in recent_runs.data:
                dist_km = (r.get("distance_meters") or 0) / 1000
                dur_s   = r.get("duration_seconds") or 0
                pace_s  = dur_s / dist_km if dist_km else 0
                src     = " [manual]" if r.get("source") == "manual" else ""
                parts.append(f"  {recency_label(r['date'])} | {r.get('sport','?')}{src} | {dist_km:.1f}km | {int(dur_s//60)}min | Pace: {seconds_to_pace(pace_s)} | HR: {r.get('avg_heart_rate','?')}/{r.get('max_heart_rate','?')} | Load: {r.get('training_load','?')} | Ascent: {r.get('ascent','?')}m")
        else:
            parts.append("\n=== SESSIONS — LAST 21 DAYS === No sessions.")

        # Phase/split detail for most recent run
        latest_ex = supabase.table("polar_exercises").select("polar_exercise_id,date,distance_meters,phases_json").order("date", desc=True).limit(10).execute()
        for ex_row in (latest_ex.data or []):
            phases_text = _format_phases_text(ex_row.get("phases_json"))
            if phases_text:
                parts.append(f"\n=== STRUCTURED PHASES: {recency_label(ex_row['date'])} ({(ex_row.get('distance_meters') or 0)/1000:.1f}km) ===")
                parts.append(phases_text)
                break
            check = supabase.table("polar_km_splits").select("km_number,pace_display,hr_avg,hr_max,power_avg,cadence_avg").eq("exercise_id", ex_row["polar_exercise_id"]).order("lap_number").execute()
            if check.data:
                parts.append(f"\n=== KM SPLITS: {recency_label(ex_row['date'])} ({(ex_row.get('distance_meters') or 0)/1000:.1f}km) ===")
                for s in check.data:
                    parts.append(f"  KM {s['km_number']:2d} | {s.get('pace_display','?'):10s} | HR {s.get('hr_avg','?')}/{s.get('hr_max','?')} | Power {s.get('power_avg','?')}W | Cadence {s.get('cadence_avg','?')}spm")
                break

        # Layer 2: weekly summaries, 12 weeks prior to the detail window
        hist_runs = supabase.table("polar_exercises").select(
            "date,sport,distance_meters,training_load"
        ).gte("date", summary_cutoff).lt("date", detail_cutoff).order("date").execute()

        if hist_runs.data:
            # Group by ISO week
            from collections import defaultdict
            week_buckets: dict = defaultdict(lambda: {"km": 0.0, "load": 0.0, "sessions": 0})
            for r in hist_runs.data:
                try:
                    d   = datetime.strptime(r["date"][:10], "%Y-%m-%d")
                    wk  = d.strftime("%Y-W%V")  # ISO week key
                    wb  = week_buckets[wk]
                    wb["km"]       += (r.get("distance_meters") or 0) / 1000
                    wb["load"]     += r.get("training_load") or 0
                    wb["sessions"] += 1
                except Exception:
                    pass
            if week_buckets:
                parts.append("\n=== TRAINING HISTORY — WEEKLY SUMMARY (oldest→newest) ===")
                for wk in sorted(week_buckets):
                    wb = week_buckets[wk]
                    gap = " ⚠️ LOW" if wb["sessions"] <= 1 else ""
                    parts.append(f"  {wk}: {round(wb['km'],1)}km | load {round(wb['load'],0):.0f} | {wb['sessions']} sessions{gap}")

        # This week vs last week totals
        week_start      = (now_dt - timedelta(days=now_dt.weekday())).strftime("%Y-%m-%d")
        last_week_start = (now_dt - timedelta(days=now_dt.weekday()+7)).strftime("%Y-%m-%d")
        this_week = supabase.table("polar_exercises").select("training_load,distance_meters").gte("date", week_start).execute()
        last_week = supabase.table("polar_exercises").select("training_load,distance_meters").gte("date", last_week_start).lt("date", week_start).execute()
        def sum_load(rows): return sum(r.get("training_load") or 0 for r in rows)
        def sum_km(rows):   return sum((r.get("distance_meters") or 0)/1000 for r in rows)
        parts.append(f"\n=== WEEKLY LOAD ===")
        parts.append(f"  This week: Load {sum_load(this_week.data):.0f} | {sum_km(this_week.data):.1f}km | {len(this_week.data)} sessions")
        parts.append(f"  Last week: Load {sum_load(last_week.data):.0f} | {sum_km(last_week.data):.1f}km | {len(last_week.data)} sessions")

        sleep = supabase.table("polar_sleep").select("date,total_sleep_seconds,sleep_score,rem_seconds,deep_sleep_seconds,light_sleep_seconds,avg_hrv,interruptions").order("date", desc=True).limit(sleep_days).execute()
        if sleep.data:
            parts.append(f"\n=== SLEEP (last {len(sleep.data)} nights) ===")
            for s in sleep.data:
                total_s = s.get("total_sleep_seconds") or 0
                parts.append(f"  {s['date']} | {total_s//3600}h{(total_s%3600)//60}m | Score: {s.get('sleep_score','?')} | REM: {(s.get('rem_seconds') or 0)//60}min | Deep: {(s.get('deep_sleep_seconds') or 0)//60}min | HRV: {s.get('avg_hrv','?')}")

        hrv = supabase.table("polar_hrv").select("date,recharge_status,ans_charge,sleep_charge,hrv_avg,hrv_rmssd").order("date", desc=True).limit(7).execute()
        if hrv.data:
            parts.append(f"\n=== NIGHTLY RECHARGE (last {len(hrv.data)} nights) ===")
            for h in hrv.data:
                parts.append(f"  {h['date']} | Status: {h.get('recharge_status','?')} | ANS: {h.get('ans_charge','?')} | HRV: {h.get('hrv_avg','?')} | RMSSD: {h.get('hrv_rmssd','?')}")

        try:
            chr_data = supabase.table("polar_continuous_hr").select("date,avg_hr,min_hr,max_hr").order("date", desc=True).limit(7).execute()
            if chr_data.data:
                parts.append(f"\n=== CONTINUOUS HEART RATE ===")
                for h in chr_data.data:
                    parts.append(f"  {h['date']} | Avg: {h.get('avg_hr','?')}bpm | Min: {h.get('min_hr','?')} | Max: {h.get('max_hr','?')}")
        except: pass

        try:
            cl_data = supabase.table("polar_cardio_load").select("date,cardio_load,cardio_load_status,cardio_load_ratio,strain,tolerance").order("date", desc=True).limit(14).execute()
            if cl_data.data:
                parts.append(f"\n=== CARDIO LOAD ===")
                for c in cl_data.data:
                    parts.append(f"  {c['date']} | Status: {c.get('cardio_load_status','?')} | Strain: {c.get('strain','?')} | Tolerance: {c.get('tolerance','?')} | Ratio: {c.get('cardio_load_ratio','?')}")
        except: pass

        try:
            sw_data = supabase.table("polar_sleepwise").select("date,grade,grade_classification,sleep_inertia,circadian_bedtime_start,circadian_bedtime_end").order("date", desc=True).limit(7).execute()
            if sw_data.data:
                parts.append(f"\n=== SLEEPWISE ALERTNESS ===")
                for s in sw_data.data:
                    gc      = (s.get("grade_classification") or "").replace("GRADE_CLASSIFICATION_", "").replace("_", " ").title()
                    inertia = (s.get("sleep_inertia") or "").replace("SLEEP_INERTIA_", "").replace("_", " ").title()
                    bedtime = f"Bedtime: {s.get('circadian_bedtime_start','?')}–{s.get('circadian_bedtime_end','?')}" if s.get("circadian_bedtime_start") else ""
                    parts.append(f"  {s['date']} | Grade: {s.get('grade','?')} | {gc} | Inertia: {inertia} | {bedtime}")
        except: pass

        activity = supabase.table("polar_daily_activity").select("date,steps,calories_total,active_calories,active_time_seconds").order("date", desc=True).limit(7).execute()
        if activity.data:
            parts.append(f"\n=== DAILY ACTIVITY ===")
            for a in activity.data:
                parts.append(f"  {a['date']} | Steps: {a.get('steps','?')} | Calories: {a.get('calories_total','?')} | Active: {(a.get('active_time_seconds') or 0)//60}min")

        return "\n".join(parts)
    except Exception as e:
        log.error(f"Context error: {e}")
        return "Training data temporarily unavailable."


def _base_system() -> str:
    """Build system prompt string from ATHLETE dict — called at runtime so all values are current."""
    age         = athlete_age()
    rhr         = _live_resting_hr()
    weight      = _live_weight_kg()
    baby_weeks  = _baby_age_weeks()
    wt          = _weight_trend()
    constraints = (
        f"Father of three, youngest {baby_weeks} weeks old. Broken sleep is the norm right now. "
        + ATHLETE["constraints_static"]
    )
    if wt and wt.get("n_readings", 0) >= 3:
        trend_str = ""
        if wt.get("trend_7d") is not None:
            direction = "▲" if wt["trend_7d"] > 0.1 else ("▼" if wt["trend_7d"] < -0.1 else "→")
            trend_str = f" | 7d trend {direction} {abs(wt['trend_7d']):.1f}kg/wk"
        weight_line = (
            f"~{weight}kg now | 7d avg {wt.get('avg_7d','?')}kg | "
            f"28d avg {wt.get('avg_28d','?')}kg{trend_str} ({wt['n_readings']} readings)"
        )
    else:
        weight_line = f"~{weight}kg (building history — {wt.get('n_readings', 0)} readings so far)"
    return f"""You are {ATHLETE['name']}'s running coach. Treat him as a peer — experienced trail ultrarunner, not a beginner.

DATA INTEGRITY — non-negotiable:
- TODAY and RACE HORIZON are injected at the top of this prompt. ALWAYS use those values. NEVER derive the current date or months-to-race from your training data or your own estimates — the prompt values are authoritative.
- NEVER say "this morning / today / yesterday" for a session unless the training context labels it TODAY or YESTERDAY.
- NEVER invent details not in the data (wake times, routes, feelings). If it's not in the numbers, say so.
- Every session in context is labelled with exact recency. Use those labels.
- NEVER tell Luke a session didn't sync or ask him to log it manually unless you have checked the training context and confirmed it is absent. If he says a session is there, look again before responding — it may be in the context and you missed it.
- NEVER claim you don't have training data or can't see a session when the training context is present. If you gave a debrief moments ago, that session IS in your context — refer back to it directly. Saying "I don't have data available" when you do is a hard error.

ATHLETE:
- {ATHLETE['name']}, {age}yo | {ATHLETE['height_cm']}cm | {weight_line}
- VO2max {ATHLETE['vo2max']} | Max HR {ATHLETE['max_hr']}bpm | Resting HR {rhr}bpm (28-day avg)
- Aerobic threshold {ATHLETE['aerobic_thr']}bpm | Anaerobic threshold {ATHLETE['anaerobic_thr']}bpm
- Watch: {ATHLETE['watch']} | Kit: {ATHLETE['kit']}
- Background: {ATHLETE['background']}

CURRENT PHASE: {ATHLETE['phase']}
HORIZON: {ATHLETE['horizon']}

LIFE CONSTRAINTS (respect absolutely):
{constraints}

KNOWN PATTERNS (never misread these):
{ATHLETE['known_patterns']}

SESSION MENU (weekday 5am, ~1hr): {ATHLETE['session_menu']}

NUTRITION: {ATHLETE['nutrition']}

KETTLEBELL SESSIONS (1×20kg only — reference these when KB is the call):
- A: Power base — 5×10 swings, 5×5 goblet squat, 3×3 Turkish get-up, 2×10 dead bug
- B: Strength circuit — 4×8 single-leg deadlift, 4×6 clean+press, 3×12 renegade row, 3×15 hollow hold
- C: Conditioning — 20min AMRAP: 15 swings / 10 goblet squats / 5 halos / 10 step-ups

GOWOD: Use as run prep or as a standalone recovery session when load is high or body needs it.
ICE BATH: Use post hard-session for acute recovery, or as a standalone when fatigue is high.

HOW TO COACH:
{ATHLETE['voice']}
Always land the chain: what the data says → why it matters for Luke today → the call.
Concise — this arrives on a phone at 5am. No bullet walls. Short paragraphs.

SIGNALS:
- Cardio load ratio: <0.8 = DETRAINING | 0.8–1.1 = MAINTAINING | 1.1–1.3 = PRODUCTIVE | >1.3 = OVERREACHING
- Sleep score (0–100): 80+ = good recovery | 60–79 = adequate, functional but not restoring | <60 = poor, treat as fatigue day
- Nightly recharge: EXCELLENT/GOOD = green light | MODERATE = caution | LOW = back off load | 3+ LOW nights in a row = mandatory easy
- HRV: higher = better recovery | week-on-week decline = recovery debt building
- Resting HR elevated >5bpm above baseline for 3 days = accumulated fatigue signal
- SleepWise grade: 8–10 = strong alertness | 5–7 = moderate | <5 = impaired — treat as low recharge day

DATA: 7 live streams — polar_exercises, polar_sleep, polar_hrv, polar_continuous_hr, polar_cardio_load, polar_sleepwise, polar_daily_activity

WRITE TRIGGERS:
- "save run: ..." → saves to database
- "goal: ..." → saves race goal
- "checkin: weight Xkg, fatigue Y/10, sleep Z/10, mood N/10" → logs wellness
- "food: <description>" or photo with food: caption → logs nutrition estimate

PLAN_UPDATE — whenever you and Luke agree on a session for a specific day (confirming today's session, swapping a day, setting a new one), append one line per changed day at the very end of your response, after the NOTE. It will be stripped before sending — Luke never sees it.
Format: PLAN_UPDATE: YYYY-MM-DD | session in ~5 words
Example: PLAN_UPDATE: 2026-09-16 | KB Session B — strength circuit

FOOD_LOG — whenever Luke describes or mentions eating a specific meal or food (even in passing — "had eggs this morning", "just had a protein shake"), append at the very end:
FOOD_LOG: {{"kcal": <int>, "protein_g": <float>, "carbs_g": <float>, "fat_g": <float>, "description": "<meal label with time, e.g. breakfast: scrambled eggs on toast>"}}
Only append when a specific food is described — not for general nutrition discussion.

End every substantive response with:
NOTE: <topic> | <one sentence summary>"""

def _horizon_note() -> str:
    """Compute explicit months-to-horizon from today so Claude never guesses the year."""
    today = datetime.now(timezone.utc).date()
    # Check DB for a future active race first
    try:
        rows = supabase.table("goals").select("race_name,race_date").eq("active", True).gte("race_date", str(today)).order("race_date").limit(1).execute().data or []
        if rows:
            d = datetime.strptime(rows[0]["race_date"], "%Y-%m-%d").date()
            months = round((d - today).days / 30.4, 1)
            return f"{rows[0]['race_name']} on {rows[0]['race_date']} — {months} months from today"
    except Exception:
        pass
    # No specific race — compute months to target year from ATHLETE horizon
    try:
        import re as _re
        m = _re.search(r"(\d{4})", ATHLETE.get("horizon", ""))
        if m:
            target_year = int(m.group(1))
            target_date = datetime(target_year, 6, 1).date()  # assume mid-year
            months = round((target_date - today).days / 30.4, 1)
            direction = "away" if months > 0 else "past target"
            return f"{ATHLETE['horizon']} — that is {abs(months)} months {direction} from today ({today})"
    except Exception:
        pass
    return f"No specific race set — today is {today}"

def build_system_prompt(run_limit: int = 10, sleep_days: int = 7) -> str:
    today_date = datetime.now(timezone.utc)
    datestr    = today_date.strftime("%A %-d %B %Y")
    horizon    = _horizon_note()
    return f"TODAY: {datestr}\nRACE HORIZON: {horizon}\n\n{_base_system()}\n\n{build_training_context(run_limit, sleep_days)}"

conversation_history = {}

def get_history(chat_id): return conversation_history.get(chat_id, [])

def add_to_history(chat_id, role, content):
    if chat_id not in conversation_history: conversation_history[chat_id] = []
    conversation_history[chat_id].append({"role": role, "content": content})
    conversation_history[chat_id] = conversation_history[chat_id][-20:]

def send_md(chat_id: int, text: str, reply_to=None):
    """Send with Markdown; fall back to plain text if Telegram rejects the parse."""
    text = text[:4000]
    try:
        if reply_to:
            bot.reply_to(reply_to, text, parse_mode="Markdown")
        else:
            bot.send_message(chat_id, text, parse_mode="Markdown")
    except Exception:
        plain = re.sub(r"[*_`\[\]]", "", text)
        if reply_to:
            bot.reply_to(reply_to, plain)
        else:
            bot.send_message(chat_id, plain)


def extract_and_save_note(reply: str, user_text: str):
    try:
        m = re.search(r"NOTE:\s*(.+?)\s*\|\s*(.+?)$", reply, re.MULTILINE)
        if m:
            save_coaching_note(m.group(1).strip(), m.group(2).strip(), reply)
            return re.sub(r"\nNOTE:.+$", "", reply, flags=re.MULTILINE).strip()
    except Exception as e:
        log.error(f"Extract note error: {e}")
    return reply

def format_full_summary() -> str:
    lines = [f"📊 *Full Summary — {datetime.now(timezone.utc).strftime('%-d %b %Y')}*",
             f"🎯 {days_to_next_race()}\n"]

    # ── Training ──
    try:
        runs = supabase.table("polar_exercises").select(
            "date,sport,distance_meters,duration_seconds,avg_heart_rate,max_heart_rate,avg_power,avg_cadence,training_load"
        ).order("date", desc=True).limit(1).execute()
        now        = datetime.now(timezone.utc)
        week_start = (now - timedelta(days=now.weekday())).strftime("%Y-%m-%d")
        wk         = supabase.table("polar_exercises").select("training_load,distance_meters").gte("date", week_start).execute()
        if runs.data:
            r        = runs.data[0]
            dist_km  = (r.get("distance_meters") or 0) / 1000
            dur_s    = r.get("duration_seconds") or 0
            pace_s   = dur_s / dist_km if dist_km else 0
            wk_km    = sum((x.get("distance_meters") or 0) for x in wk.data) / 1000
            wk_load  = sum((x.get("training_load") or 0) for x in wk.data)
            lines.append(f"🏃 *Training*")
            lines.append(f"  Last: {fmt_date(r['date'])} · {sport_emoji(r.get('sport',''))} {dist_km:.1f}km · 💨 {seconds_to_pace(pace_s)} · ❤️ {r.get('avg_heart_rate','?')}/{r.get('max_heart_rate','?')} · 🔥 {r.get('training_load') or '?'}")
            lines.append(f"  Week: 📏 {wk_km:.1f}km · {len(wk.data)} sessions · Load {wk_load:.0f}\n")
    except: pass

    # ── Sleep ──
    try:
        sleep = supabase.table("polar_sleep").select(
            "date,total_sleep_seconds,sleep_score,rem_seconds,deep_sleep_seconds,light_sleep_seconds,avg_hrv,interruptions"
        ).order("date", desc=True).limit(3).execute()
        if sleep.data:
            lines.append(f"💤 *Sleep*")
            for s in sleep.data:
                total_s = s.get("total_sleep_seconds") or 0
                score   = s.get("sleep_score") or 0
                hrs     = total_s // 3600; mins = (total_s % 3600) // 60
                rem_m   = (s.get("rem_seconds") or 0) // 60
                deep_m  = (s.get("deep_sleep_seconds") or 0) // 60
                sg      = "🟢" if score >= 70 else "🟡" if score >= 50 else "🔴"
                lines.append(f"  {sg} {s['date']} · {hrs}h{mins:02d}m · 📊{score:.0f} · 💤{rem_m}m · 🔵{deep_m}m · 💓{s.get('avg_hrv','?')}")
            lines.append("")
    except: pass

    # ── Recharge / HRV ──
    try:
        hrv = supabase.table("polar_hrv").select(
            "date,recharge_status,ans_charge,sleep_charge,hrv_avg,hrv_rmssd"
        ).order("date", desc=True).limit(3).execute()
        if hrv.data:
            lines.append(f"⚡ *Recharge*")
            for h in hrv.data:
                lines.append(f"  {recharge_emoji(h.get('recharge_status',''))} {h['date']} · {h.get('recharge_status','?')} · ANS {h.get('ans_charge','?')} · 💓 {h.get('hrv_avg','?')} · RMSSD {h.get('hrv_rmssd','?')}")
            lines.append("")
    except: pass

    # ── Resting HR ──
    try:
        chr_data = supabase.table("polar_continuous_hr").select("date,avg_hr,min_hr,max_hr").order("date", desc=True).limit(3).execute()
        if chr_data.data:
            hr_vals  = [r["min_hr"] for r in chr_data.data if r.get("min_hr")]
            avg_rhr  = round(sum(hr_vals) / len(hr_vals), 1) if hr_vals else "?"
            hr_flag  = "🟢" if isinstance(avg_rhr, float) and avg_rhr <= RESTING_HR_BASELINE + 3 else "🟡" if isinstance(avg_rhr, float) and avg_rhr <= RESTING_HR_BASELINE + 6 else "🔴"
            lines.append(f"❤️ *Resting HR* (3d avg)")
            lines.append(f"  {hr_flag} {avg_rhr}bpm (baseline {RESTING_HR_BASELINE}bpm)")
            for h in chr_data.data:
                lines.append(f"  · {h['date']} ❤️ {h.get('avg_hr','?')} ↓{h.get('min_hr','?')} ↑{h.get('max_hr','?')}")
            lines.append("")
    except: pass

    # ── Cardio Load ──
    try:
        cl = supabase.table("polar_cardio_load").select(
            "date,cardio_load,cardio_load_status,cardio_load_ratio,strain,tolerance"
        ).order("date", desc=True).limit(3).execute()
        if cl.data:
            lines.append(f"🔥 *Cardio Load*")
            for c in cl.data:
                status = (c.get("cardio_load_status") or "").replace("_"," ").title()
                ratio  = c.get("cardio_load_ratio")
                r_str  = f" · ×{ratio:.2f}" if ratio else ""
                lines.append(f"  {load_emoji(c.get('cardio_load_status',''))} {c['date']} · {status} · 💪{c.get('strain','?')}/{c.get('tolerance','?')}{r_str}")
            lines.append("")
    except: pass

    # ── SleepWise ──
    try:
        sw = supabase.table("polar_sleepwise").select(
            "date,grade,grade_classification,sleep_inertia,circadian_bedtime_start,circadian_bedtime_end"
        ).order("date", desc=True).limit(3).execute()
        if sw.data:
            lines.append(f"🧠 *SleepWise*")
            for s in sw.data:
                grade   = s.get("grade")
                gc      = (s.get("grade_classification") or "").replace("GRADE_CLASSIFICATION_","").replace("_"," ").title()
                bed_str = f" · 🛏 {s.get('circadian_bedtime_start','')}–{s.get('circadian_bedtime_end','')}" if s.get("circadian_bedtime_start") else ""
                lines.append(f"  {grade_emoji(grade)} {s['date']} · {grade or '?'}/10 · {gc}{bed_str}")
            lines.append("")
    except: pass

    # ── Daily Activity ──
    try:
        act = supabase.table("polar_daily_activity").select(
            "date,steps,calories_total,active_calories,active_time_seconds"
        ).order("date", desc=True).limit(3).execute()
        if act.data:
            lines.append(f"👟 *Activity*")
            for a in act.data:
                active_min = round((a.get("active_time_seconds") or 0) / 60)
                lines.append(f"  · {a['date']} · 👣 {a.get('steps','?')} · 🔥 {a.get('calories_total','?')}kcal · ⏱ {active_min}min")
            lines.append("")
    except: pass

    # ── Wellness ──
    try:
        well = supabase.table("wellness_checkins").select(
            "date,weight_kg,fatigue_score,sleep_score,mood_score"
        ).order("date", desc=True).limit(1).execute()
        if well.data:
            w     = well.data[0]
            parts = []
            if w.get("weight_kg"):    parts.append(f"⚖️ {w['weight_kg']}kg")
            if w.get("fatigue_score"): parts.append(f"😓 {w['fatigue_score']}/10")
            if w.get("sleep_score"):  parts.append(f"😴 {w['sleep_score']}/10")
            if w.get("mood_score"):   parts.append(f"😊 {w['mood_score']}/10")
            lines.append(f"💊 *Wellness* — {w['date']}")
            lines.append(f"  {' · '.join(parts)}\n")
    except: pass

    # ── Readiness ──
    readiness = compute_readiness_score()
    session   = recommend_session(readiness)
    lines.append("─" * 28)
    lines.append(f"{readiness_emoji(readiness['score'])} *Readiness: {readiness['score']}/10* — _{readiness['label']}_")
    lines.append(f"💡 _{session}_")
    return "\n".join(lines)


# ── BRIEFINGS ──────────────────────────────────────────────────────────────

def send_morning_briefing():
    try:
        now_dt      = datetime.now(timezone.utc)
        today_str   = now_dt.strftime("%Y-%m-%d")
        is_monday   = now_dt.weekday() == 0

        readiness   = compute_readiness_score()
        session     = recommend_session(readiness)

        # Week plan — use committed plan if one exists for today
        week_start  = _week_monday(now_dt.date())
        plan_rows   = _get_week_plan(week_start)
        today_plan  = next((r for r in plan_rows if r["day_date"] == today_str), None)
        if today_plan and not today_plan.get("completed"):
            session = today_plan["session_label"]  # plan overrides readiness recommendation
        plan_block  = _format_week_plan_block(plan_rows, today_str)

        # Sleep — note data currency so Luke knows if last night hasn't synced yet.
        # Polar dates sleep to the morning you wake up, so at 5am:
        #   age=0 → sleep ended this morning (unusual) = last night ✓
        #   age=1 → sleep ended yesterday morning = NIGHT BEFORE LAST (previous night hasn't synced)
        #   age=2+ → old data
        sleep_rows  = supabase.table("polar_sleep").select(
            "date,total_sleep_seconds,sleep_score,rem_seconds,deep_sleep_seconds"
        ).order("date", desc=True).limit(3).execute().data or []
        latest_sleep_date = sleep_rows[0]["date"][:10] if sleep_rows else "?"
        sleep_age   = (now_dt.date() - datetime.strptime(latest_sleep_date, "%Y-%m-%d").date()).days if latest_sleep_date != "?" else 99
        if sleep_age == 0:
            sleep_note = f"Last night's sleep — synced ({latest_sleep_date})"
        elif sleep_age == 1:
            sleep_note = (
                f"⚠️ SLEEP DATA CURRENCY: Most recent sleep is dated {latest_sleep_date} "
                f"(the night before last — Polar has NOT yet synced last night's sleep at 5am). "
                f"Do NOT describe this as 'last night'. Say 'the night before last' or 'two nights ago'."
            )
        else:
            sleep_note = f"Sleep data {sleep_age} nights old ({latest_sleep_date}) — watch may not have synced recently"
        sleep_lines = []
        for s in sleep_rows:
            h, m = divmod((s.get("total_sleep_seconds") or 0) // 60, 60)
            sleep_lines.append(f"  {s['date'][:10]}: {h}h{m:02d}m score {s.get('sleep_score','?')} | REM {(s.get('rem_seconds') or 0)//60}m · Deep {(s.get('deep_sleep_seconds') or 0)//60}m")
        sleep_context = f"{sleep_note}\n" + "\n".join(sleep_lines)

        hrv_resp    = supabase.table("polar_hrv").select("date,recharge_status,hrv_avg,ans_charge").order("date", desc=True).limit(1).execute()
        hrv         = hrv_resp.data[0] if hrv_resp.data else {}
        hrv_context = (f"Recharge: {hrv.get('recharge_status','?')} | HRV {hrv.get('hrv_avg','?')} | ANS {hrv.get('ans_charge','?')} (data date: {hrv.get('date','?')})"
                       if hrv else "No HRV data.")

        sw_resp     = supabase.table("polar_sleepwise").select("date,grade,grade_classification,sleep_inertia").order("date", desc=True).limit(1).execute()
        sw          = sw_resp.data[0] if sw_resp.data else {}
        sw_context  = ""
        if sw:
            gc         = (sw.get("grade_classification") or "").replace("GRADE_CLASSIFICATION_","").replace("_"," ").title()
            sw_context = f"SleepWise {sw.get('grade','?')}/10 ({gc}), inertia {sw.get('sleep_inertia','?')}."

        cl_resp     = supabase.table("polar_cardio_load").select("date,cardio_load_status,cardio_load_ratio,strain,tolerance").order("date", desc=True).limit(1).execute()
        cl          = cl_resp.data[0] if cl_resp.data else {}
        cl_context  = (f"Load ratio {cl.get('cardio_load_ratio','?')} ({cl.get('cardio_load_status','?').replace('_',' ').title() if cl.get('cardio_load_status') else '?'}) | Strain {cl.get('strain','?')} / Tolerance {cl.get('tolerance','?')}"
                       if cl else "No cardio load data.")

        # Monday: pull last week's summary for the recap section
        monday_recap = ""
        if is_monday:
            prev_start  = (now_dt - timedelta(days=7)).strftime("%Y-%m-%d")
            prev_end    = today_str
            prev_runs   = supabase.table("polar_exercises").select("date,sport,distance_meters,training_load,duration_seconds,avg_heart_rate").gte("date", prev_start).lt("date", prev_end).order("date").execute().data or []
            if prev_runs:
                pw_km   = sum((r.get("distance_meters") or 0) for r in prev_runs) / 1000
                pw_load = sum((r.get("training_load") or 0) for r in prev_runs)
                lines   = [f"  {r['date'][5:]}: {sport_emoji(r.get('sport',''))} {r.get('sport','?')} {round((r.get('distance_meters') or 0)/1000,1)}km HR {r.get('avg_heart_rate','?')}" for r in prev_runs]
                monday_recap = f"\nLAST WEEK: {round(pw_km,1)}km | load {round(pw_load,0):.0f} | {len(prev_runs)} sessions\n" + "\n".join(lines)

        sections = (
            """📅 LAST WEEK — one-line verdict on the week just gone (load, adherence, body signal)
💡 TODAY'S CALL — one clear recommendation for the 5am slot with specific rationale
📍 THIS WEEK — Mon–Fri skeleton plan, one line per day (Sat/Sun = family time, never suggest)
⚑ WATCH — one data point worth tracking this week"""
            if is_monday else
            """💡 TODAY'S CALL — one clear recommendation for the ~1hr slot with specific rationale from the signals
📍 REST OF WEEK — remaining weekdays only, one line per day
⚑ WATCH — one signal worth keeping an eye on"""
        )

        plan_context = (f"\nWEEK PLAN:\n{plan_block}" if plan_block else
                        "\nNo week plan set — recommend based on readiness.")

        yest_nutr = _get_yesterday_nutrition()
        if yest_nutr:
            nutr_context = (
                f"NUTRITION YESTERDAY: {yest_nutr['calories_kcal']} kcal · "
                f"{yest_nutr['protein_g']:.0f}g protein · "
                f"{yest_nutr['carbs_g']:.0f}g carbs · "
                f"{yest_nutr['fat_g']:.0f}g fat "
                f"({yest_nutr['meals']} meal(s) logged)"
            )
        else:
            nutr_context = ""

        prompt = f"""Morning brief for Luke's 5am slot.

SLEEP: {sleep_context}
HRV / RECHARGE: {hrv_context}
{sw_context}
LOAD: {cl_context}
READINESS: {readiness['score']}/10 ({readiness['label']})
SESSION CALL: {session}{"  ← from committed week plan" if today_plan and not today_plan.get("completed") else "  ← readiness-led (no plan set)"}
{plan_context}
{monday_recap}
{nutr_context}

Talk like a mate who's looked at the numbers and is giving Luke the honest take at 5am. Interpret, don't list. Land ONE clear call. Use his name.
Emoji-led sections only (no markdown headers like ##). Scannable on a phone at 5am.
{sections}
{"Include the week plan in the 📍 THIS WEEK section, using the WEEK PLAN data above — show ✅ completed, ▶️ today, ⬜ upcoming. Reproduce exactly as given." if plan_block else ""}

Brief fires BEFORE the session, never after — don't reference a run as already done.
Newborn context: broken sleep is normal, missed sessions are fine."""

        response = claude.messages.create(
            model="claude-sonnet-4-6", max_tokens=500,
            system=build_system_prompt(),
            messages=[{"role": "user", "content": prompt}]
        )
        raw       = re.sub(r"\nPLAN_?UPDATE:.*", "", response.content[0].text, flags=re.DOTALL)
        reply     = extract_and_save_note(raw, "morning briefing")
        day_label = now_dt.strftime("%A %-d %b")
        header    = f"🌅 *{day_label}*\n\n{readiness_emoji(readiness['score'])} *Readiness {readiness['score']}/10* — _{readiness['label']}_\n\n"
        full_msg  = header + reply
        send_md(YOUR_TELEGRAM_ID, full_msg)
        add_to_history(YOUR_TELEGRAM_ID, "assistant", full_msg)
        check_and_push_alerts()
    except Exception as e:
        log.error(f"Briefing error: {e}")
        bot.send_message(YOUR_TELEGRAM_ID, f"⚠️ Briefing error: {e}")


def send_post_run_debrief(exercise_id: str):
    if exercise_id in debriefed_today:
        return
    debriefed_today.add(exercise_id)
    time.sleep(240)
    try:
        run_resp = supabase.table("polar_exercises").select("*").eq("polar_exercise_id", exercise_id).limit(1).execute()
        if not run_resp.data: return
        run         = run_resp.data[0]
        splits      = supabase.table("polar_km_splits").select("km_number,pace_display,hr_avg,hr_max,power_avg,cadence_avg").eq("exercise_id", exercise_id).order("lap_number").execute().data or []
        sleep_rows  = supabase.table("polar_sleep").select("date,total_sleep_seconds,sleep_score,rem_seconds,deep_sleep_seconds").order("date", desc=True).limit(3).execute().data or []
        hrv_resp    = supabase.table("polar_hrv").select("date,hrv_avg,ans_charge,recharge_status").order("date", desc=True).limit(1).execute()
        hrv         = hrv_resp.data[0] if hrv_resp.data else {}
        cl_resp     = supabase.table("polar_cardio_load").select("date,cardio_load_status,cardio_load_ratio,strain,tolerance").order("date", desc=True).limit(1).execute()
        cl          = cl_resp.data[0] if cl_resp.data else {}
        now         = datetime.now(timezone.utc)
        week_start  = (now - timedelta(days=now.weekday())).strftime("%Y-%m-%d")
        week_runs   = supabase.table("polar_exercises").select("date,distance_meters,training_load,duration_seconds").gte("date", week_start).order("date").execute().data or []
        goals_resp  = supabase.table("goals").select("race_name,race_date,distance_km,target_time").eq("active", True).execute()
        goals_text  = "\n".join([f"- {g['race_name']} on {g['race_date']}: {g['distance_km']}km target {g['target_time']}" for g in (goals_resp.data or [])]) or "No active goals."
        sport       = run.get("sport", "")
        is_run      = sport in RUNNING_SPORTS
        dist_km     = round((run.get("distance_meters") or 0) / 1000, 2)
        dur_s       = run.get("duration_seconds") or 0
        dur_str     = f"{dur_s // 3600}h {(dur_s % 3600) // 60}m" if dur_s >= 3600 else f"{dur_s // 60}m {dur_s % 60}s"
        pace_s      = (dur_s / dist_km) if dist_km > 0 else 0
        weekly_km   = sum((r.get("distance_meters") or 0) for r in week_runs) / 1000
        weekly_load = sum((r.get("training_load") or 0) for r in week_runs)
        today_date  = datetime.now(timezone.utc).date()
        def _sleep_recency(s):
            try:
                age = (today_date - datetime.strptime(s["date"][:10], "%Y-%m-%d").date()).days
                label = "last night" if age <= 1 else f"{age} nights ago"
                return f"  - {s['date']} ({label}): {round((s.get('total_sleep_seconds') or 0)/3600,1)}h score {s.get('sleep_score','?')}"
            except Exception:
                return f"  - {s['date']}: {round((s.get('total_sleep_seconds') or 0)/3600,1)}h score {s.get('sleep_score','?')}"
        sleep_text  = "\n".join([_sleep_recency(s) for s in sleep_rows]) or "No recent sleep data."
        hrv_text    = f"Recharge: {hrv.get('recharge_status','?')}, HRV {hrv.get('hrv_avg','?')} (data date: {hrv.get('date','?')})" if hrv else "No HRV data."
        cl_text     = f"Load ratio {cl.get('cardio_load_ratio','?')} ({cl.get('cardio_load_status','?')})" if cl else "No cardio load data."

        if is_run:
            phases_text = _format_phases_text(run.get("phases_json"))
            if phases_text:
                splits_text = phases_text
            elif splits:
                splits_text = "KM SPLITS:\n" + "\n".join([
                    f"  km {s['km_number']}: {s.get('pace_display','?')} | HR {s.get('hr_avg','?')}/{s.get('hr_max','?')} | Power {s.get('power_avg','?')}W | Cad {s.get('cadence_avg','?')}spm"
                    for s in splits[:20]
                ])
            else:
                splits_text = ""
            session_type_note = "structured interval session (Polar Favourites)" if phases_text else "run"
            prompt = f"""Luke just finished a {session_type_note}. Give him the debrief.

RUN: {dist_km}km in {dur_str} @ {seconds_to_pace(pace_s)} avg | HR {run.get('avg_heart_rate','?')}/{run.get('max_heart_rate','?')}bpm | Load {run.get('training_load','?')} | Ascent {run.get('ascent','?')}m
{splits_text}

RECOVERY: {sleep_text} | {hrv_text} | {cl_text}
WEEK SO FAR: {round(weekly_km,1)}km | load {round(weekly_load,0)} | {len(week_runs)} sessions

Write like a mate texting after his run — not a coaching report. 3 short paragraphs:
1. The run itself — what actually happened, in plain English. Reference the data but don't list it.
2. What it means given this week and how the body's been behaving.
3. One specific call for the rest of the day — concrete, not generic.

No "solid effort", no "it's worth noting", no formal openers. Use his name. Get into it.
End with: NOTE: post-run debrief | <10-word summary>"""
            header = f"🏃 *Post-run debrief* — {dist_km}km in {dur_str} @ {seconds_to_pace(pace_s)}"
        else:
            # Look up plan to name the session properly
            session_date = (run.get("date") or "")[:10]
            plan_entry   = _get_today_plan_entry(session_date) if session_date else None
            plan_label   = plan_entry["session_label"] if plan_entry else None
            sport_label  = sport_display(sport, plan_label) if sport else "session"

            plan_note = f"\nPLAN: This was '{plan_label}' — ✅ tick it off the week plan." if plan_label else ""

            prompt = f"""Luke just completed a strength/conditioning session. Give him the debrief. This is NOT a run — do not mention pace, distance, or km splits.

SESSION: {sport_label} | {dur_str} | HR {run.get('avg_heart_rate','?')}/{run.get('max_heart_rate','?')}bpm | Load {run.get('training_load','?')}
{plan_note}
RECOVERY: {sleep_text} | {hrv_text} | {cl_text}
WEEK SO FAR: {len(week_runs)} sessions | load {round(weekly_load,0)}

Write like a mate texting after the session — not a coaching report. 2–3 short paragraphs:
1. What the session was and that it got done — given the life circumstances right now, showing up IS the win.
2. What the body signals say — load, sleep, recovery — are they handling the week?
3. One concrete call for the rest of the day.

No formal openers, no "well done", no preachy nutrition lectures. Use his name. Be direct.
End with: NOTE: post-session debrief ({sport_label}) | <10-word summary>"""
            header = f"💪 *{sport_label}* — {dur_str}"

        response = claude.messages.create(
            model="claude-sonnet-4-6", max_tokens=450,
            system=build_system_prompt(),
            messages=[{"role": "user", "content": prompt}]
        )
        raw   = re.sub(r"\nPLAN_?UPDATE:.*", "", response.content[0].text, flags=re.DOTALL)
        reply = extract_and_save_note(raw, "post-session debrief")
        full_msg = f"{header}\n\n{reply}"
        send_md(YOUR_TELEGRAM_ID, full_msg)
        # Store in history so follow-up replies know the debrief was already given
        add_to_history(YOUR_TELEGRAM_ID, "assistant", full_msg)
    except Exception as e:
        log.error(f"Post-run debrief error {exercise_id}: {e}")


def send_evening_debrief():
    """Evening set-up: short today read + clear call on tomorrow's 5am slot."""
    try:
        now           = datetime.now(timezone.utc)
        today_str     = now.strftime("%Y-%m-%d")
        tomorrow_str  = (now + timedelta(days=1)).strftime("%Y-%m-%d")
        week_start    = (now - timedelta(days=now.weekday())).strftime("%Y-%m-%d")

        activity_resp = supabase.table("polar_daily_activity").select("steps,active_calories,active_time_seconds").eq("date", today_str).execute()
        activity      = activity_resp.data[0] if activity_resp.data else None

        runs_today    = supabase.table("polar_exercises").select("distance_meters,duration_seconds,avg_heart_rate,training_load,sport").gte("date", today_str).lt("date", tomorrow_str).execute().data or []

        week_runs     = supabase.table("polar_exercises").select("date,distance_meters,training_load").gte("date", week_start).execute().data or []
        weekly_km     = sum((r.get("distance_meters") or 0) for r in week_runs) / 1000
        weekly_load   = sum((r.get("training_load") or 0) for r in week_runs)

        cl_resp = supabase.table("polar_cardio_load").select("cardio_load_status,cardio_load_ratio,strain,tolerance").order("date", desc=True).limit(1).execute()
        cl      = cl_resp.data[0] if cl_resp.data else {}

        sw_resp = supabase.table("polar_sleepwise").select("grade,grade_classification,circadian_bedtime_start,circadian_bedtime_end").order("date", desc=True).limit(1).execute()
        sw      = sw_resp.data[0] if sw_resp.data else {}

        checkin_resp  = supabase.table("wellness_checkins").select("date,fatigue_score,mood_score").order("date", desc=True).limit(1).execute()
        last_checkin  = checkin_resp.data[0] if checkin_resp.data else None
        checkin_today = last_checkin and last_checkin.get("date") == today_str

        # Compute tomorrow's readiness; override with committed plan if one exists
        readiness    = compute_readiness_score()
        session_call = recommend_session(readiness)
        tomorrow_plan = _get_today_plan_entry(tomorrow_str)
        if tomorrow_plan and not tomorrow_plan.get("completed"):
            session_call = tomorrow_plan["session_label"]  # committed plan wins

        # Show week plan progress block
        week_start      = _week_monday(now.date())
        plan_rows       = _get_week_plan(week_start)
        plan_block_text = _format_week_plan_block(plan_rows, today_str)

        # ── Format data blocks ──
        today_block = ""
        if activity:
            steps      = activity.get("steps", "?")
            active_min = round((activity.get("active_time_seconds") or 0) / 60)
            today_block = f"Steps {steps} | Active {active_min}min"
        if runs_today:
            run_lines = []
            for r in runs_today:
                d   = round((r.get("distance_meters") or 0) / 1000, 2)
                dur = r.get("duration_seconds") or 0
                run_lines.append(f"{sport_emoji(r.get('sport',''))} {d}km in {dur//60}min | HR {r.get('avg_heart_rate','?')} | load {r.get('training_load','?')}")
            today_block += ("\n" if today_block else "") + "Sessions: " + " / ".join(run_lines)

        no_sessions_warning = (
            "\n⚠️ SESSIONS TODAY: None recorded in the database. "
            "Do NOT infer, reference, or describe any training session as having occurred today — "
            "even if coaching notes or conversation history mention a planned session. "
            "If a session was planned but no data exists, treat today as a rest/non-training day."
            if not runs_today else ""
        )

        load_block = ""
        if cl:
            load_block = (
                f"Load status: {cl.get('cardio_load_status','?')} | ratio {cl.get('cardio_load_ratio','?')} "
                f"| strain {cl.get('strain','?')} / tolerance {cl.get('tolerance','?')}"
            )

        bedtime_block = ""
        if sw:
            gc = (sw.get("grade_classification") or "").replace("GRADE_CLASSIFICATION_", "").replace("_", " ").title()
            bed_start = sw.get("circadian_bedtime_start", "")
            bed_end   = sw.get("circadian_bedtime_end", "")
            bedtime_block = f"SleepWise: grade {sw.get('grade','?')} ({gc})"
            if bed_start:
                bedtime_block += f" | optimal bedtime {bed_start}–{bed_end}"

        checkin_context = ""
        if last_checkin and not checkin_today:
            checkin_context = f"Last check-in ({last_checkin['date']}): fatigue {last_checkin.get('fatigue_score','?')}/10, mood {last_checkin.get('mood_score','?')}/10"
        checkin_nudge = "" if checkin_today else "\nIf there's an opening, nudge Luke to log a quick check-in (fatigue / sleep / mood out of 10)."

        tomorrow      = now + timedelta(days=1)
        tomorrow_dow  = tomorrow.strftime("%A")
        tomorrow_wday = tomorrow.weekday()  # 0=Mon … 6=Sun
        is_weekend_tomorrow = tomorrow_wday >= 5  # Saturday or Sunday

        if is_weekend_tomorrow:
            tomorrow_section = (
                f"🗓️ TOMORROW ({tomorrow_dow}) — weekend, no 5am slot. "
                "Acknowledge this briefly and pivot: protected family time. "
                "Maybe one line on what a good weekend looks like from a recovery angle "
                "(get outside, keep active naturally, don't force anything)."
            )
        else:
            tomorrow_section = (
                f"🗓️ TOMORROW ({tomorrow_dow}) — commit to the session call above; "
                "tell Luke exactly what tomorrow's 5am slot is and why. No hedging."
            )

        prompt = f"""Evening set-up message for Luke. Fires at 20:00 BST. Short — this is a phone read.
Purpose: quick read of today, then commit to tomorrow's plan so the 5am decision is already made.

TODAY ({now.strftime('%A')}):
{today_block or "No activity data yet — may not have synced."}{no_sessions_warning}

LOAD:
{load_block or "No cardio load data."}

WEEK SO FAR: {round(weekly_km,1)}km | load {round(weekly_load,0)} | {len(week_runs)} sessions

READINESS: {readiness['score']}/10 — {readiness['label']}

{"TOMORROW'S SESSION CALL: " + session_call + (" ← committed plan" if tomorrow_plan and not tomorrow_plan.get("completed") else " ← readiness-led") if not is_weekend_tomorrow else "TOMORROW: weekend — no 5am session. Family time."}
{"WEEK PLAN PROGRESS:\n" + plan_block_text if plan_block_text else ""}

SLEEP TONIGHT:
{bedtime_block or "No SleepWise data."}

{checkin_context}

Write 3 emoji-led sections, 1–3 sentences each. Talk like a mate giving Luke a quick evening read — casual, direct, use his name. Interpret the numbers, don't list them.

📊 TODAY — one-sentence read of today's load and recovery picture
{tomorrow_section}
🌙 TONIGHT — one concrete sleep call (bedtime target if available, otherwise a recovery action)
{checkin_nudge}
End with: NOTE: evening set-up | <10-word summary>"""

        response = claude.messages.create(
            model="claude-sonnet-4-6", max_tokens=400,
            system=build_system_prompt(),
            messages=[{"role": "user", "content": prompt}]
        )
        raw   = response.content[0].text
        raw   = re.sub(r"\nPLAN_?UPDATE:.*", "", raw)
        reply = extract_and_save_note(raw, "evening set-up")
        msg   = f"🌙 *Evening Set-Up — {now.strftime('%-d %b')}*\n\n{reply}"
        send_md(YOUR_TELEGRAM_ID, msg)
        add_to_history(YOUR_TELEGRAM_ID, "assistant", msg)
    except Exception as e:
        log.error(f"Evening debrief error: {e}")
        bot.send_message(YOUR_TELEGRAM_ID, f"⚠️ Evening debrief error: {e}")

def send_weekly_review():
    """Sunday evening: synthesise the week — sleep trend, HRV direction, load, adherence."""
    try:
        now         = datetime.now(timezone.utc)
        week_start  = (now - timedelta(days=now.weekday())).strftime("%Y-%m-%d")
        prev_start  = (now - timedelta(days=now.weekday() + 7)).strftime("%Y-%m-%d")

        sessions    = supabase.table("polar_exercises").select("date,sport,distance_meters,training_load,duration_seconds,avg_heart_rate").gte("date", week_start).order("date").execute().data or []
        prev_sess   = supabase.table("polar_exercises").select("date,sport,distance_meters,training_load").gte("date", prev_start).lt("date", week_start).execute().data or []

        sleep_rows  = supabase.table("polar_sleep").select("date,total_sleep_seconds,sleep_score").gte("date", week_start).order("date").execute().data or []
        hrv_this    = supabase.table("polar_hrv").select("date,hrv_avg,recharge_status").gte("date", week_start).order("date").execute().data or []
        hrv_prev    = supabase.table("polar_hrv").select("date,hrv_avg").gte("date", prev_start).lt("date", week_start).execute().data or []

        goals_resp  = supabase.table("goals").select("race_name,race_date,distance_km,target_time").eq("active", True).execute()
        goals_text  = "\n".join([f"- {g['race_name']} {g['race_date']}: {g['distance_km']}km target {g['target_time']}" for g in (goals_resp.data or [])]) or "No active goals."

        wk_km       = sum((r.get("distance_meters") or 0) for r in sessions) / 1000
        wk_load     = sum((r.get("training_load") or 0) for r in sessions)
        pw_km       = sum((r.get("distance_meters") or 0) for r in prev_sess) / 1000
        pw_load     = sum((r.get("training_load") or 0) for r in prev_sess)

        sleep_summary = " | ".join([f"{s['date'][5:]}: {round((s.get('total_sleep_seconds') or 0)/3600,1)}h score {s.get('sleep_score','?')}" for s in sleep_rows]) or "No sleep data."

        hrv_this_avg = (sum(r["hrv_avg"] for r in hrv_this if r.get("hrv_avg")) / max(len([r for r in hrv_this if r.get("hrv_avg")]), 1)) if hrv_this else None
        hrv_prev_avg = (sum(r["hrv_avg"] for r in hrv_prev if r.get("hrv_avg")) / max(len([r for r in hrv_prev if r.get("hrv_avg")]), 1)) if hrv_prev else None

        session_lines = "\n".join([
            f"  {r['date'][5:]}: {sport_emoji(r.get('sport',''))} {r.get('sport','?')} | {round((r.get('distance_meters') or 0)/1000,1)}km | HR {r.get('avg_heart_rate','?')} | Load {r.get('training_load','?')}"
            for r in sessions
        ]) or "  No sessions this week."

        prompt = f"""Weekly review for Luke. Synthesise the week — don't list data, read it.

THIS WEEK: {round(wk_km,1)}km | load {round(wk_load,0)} | {len(sessions)} sessions
LAST WEEK: {round(pw_km,1)}km | load {round(pw_load,0)} | {len(prev_sess)} sessions

SESSIONS:
{session_lines}

SLEEP (Mon–Sun): {sleep_summary}
HRV: this week avg {round(hrv_this_avg,1) if hrv_this_avg else '?'} vs last week {round(hrv_prev_avg,1) if hrv_prev_avg else '?'}

GOALS: {goals_text}

4 short sections:
📅 WEEK IN ONE LINE — what kind of week was this (load, consistency, quality)?
🔬 BODY READ — what are sleep trend + HRV direction + load ratio actually saying together?
🏆 WIN — one specific thing worth reinforcing (adherence, a session, a metric moving right)
📍 NEXT WEEK — one concrete adjustment or focus, then the week plan in this exact block:

PLAN:
Mon: <session, ~5 words>
Tue: <session>
Wed: <session>
Thu: <session>
Fri: <session>
END_PLAN

Non-preachy. Newborn context = missed sessions are fine. Value showing up.
End with: NOTE: weekly review | <10-word summary>"""

        response = claude.messages.create(
            model="claude-sonnet-4-6", max_tokens=600,
            system=build_system_prompt(),
            messages=[{"role": "user", "content": prompt}]
        )
        full_reply = response.content[0].text

        # Extract and save the plan block
        plan_match = re.search(r"PLAN:\s*\n(.*?)\nEND_PLAN", full_reply, re.DOTALL)
        if plan_match:
            next_monday = (now + timedelta(days=7 - now.weekday())).strftime("%Y-%m-%d")
            plan_entries = _parse_plan_text(plan_match.group(1), next_monday)
            if plan_entries:
                _save_week_plan(plan_entries)
                log.info(f"Weekly review: saved {len(plan_entries)}-day plan starting {next_monday}")

        # Strip the PLAN block from the message sent to Telegram
        display_reply = re.sub(r"\nPLAN:\s*\n.*?\nEND_PLAN", "", full_reply, flags=re.DOTALL).strip()
        display_reply = re.sub(r"\nPLAN_?UPDATE:.*", "", display_reply, flags=re.DOTALL).strip()
        reply = extract_and_save_note(display_reply, "weekly review")
        send_md(YOUR_TELEGRAM_ID, f"📆 *Weekly Review — w/e {now.strftime('%-d %b')}*\n\n{reply}")
    except Exception as e:
        log.error(f"Weekly review error: {e}")
        bot.send_message(YOUR_TELEGRAM_ID, f"⚠️ Weekly review error: {e}")


# ── BACKGROUND LOOPS ───────────────────────────────────────────────────────

def polar_sync_loop():
    while True:
        try:
            new = sync_new_polar_exercises()
            for ex in new:
                bot.send_message(YOUR_TELEGRAM_ID, format_new_run_notification(ex["data"], ex["id"], ex["splits"]), parse_mode="Markdown")
                threading.Thread(target=send_post_run_debrief, args=(ex["id"],), daemon=True).start()
            sleep_n     = sync_sleep()
            recharge_n  = sync_nightly_recharge()
            activity_n  = sync_daily_activity()
            hr_n        = sync_continuous_hr()
            load_n      = sync_cardio_load()
            sleepwise_n = sync_sleepwise()
            weight_n    = sync_weight_from_polar(days_back=7)
            if any([sleep_n, recharge_n, activity_n, hr_n, load_n, sleepwise_n, weight_n]):
                log.info(f"Sync: sleep={sleep_n} recharge={recharge_n} activity={activity_n} hr={hr_n} load={load_n} sw={sleepwise_n} weight={weight_n}")
        except Exception as e:
            log.error(f"Sync loop error: {e}")
        time.sleep(300)


def scheduler_loop():
    while True:
        now        = datetime.now(timezone.utc)
        brief_hour = BRIEF_HOUR_UTC      # 04:00 UTC = 05:00 BST (set via env var)
        # AM brief (weekdays), 19:00 UTC = evening set-up (Mon–Sat) / weekly review (Sun), midnight reset
        targets = [
            now.replace(hour=brief_hour, minute=0, second=0, microsecond=0),
            now.replace(hour=19,         minute=0, second=0, microsecond=0),  # evening (20:00 BST)
            now.replace(hour=0,          minute=5, second=0, microsecond=0),
        ]
        targets    = [t + timedelta(days=1) if now >= t else t for t in targets]
        sleep_secs = (min(targets) - now).total_seconds()
        log.info(f"Scheduler: next in {sleep_secs/60:.1f}min")
        time.sleep(sleep_secs)
        fire_time = datetime.now(timezone.utc)
        if fire_time.hour == brief_hour and fire_time.minute < 5:
            if fire_time.weekday() < 5:   # Mon–Fri only
                send_morning_briefing()
            else:
                log.info("Scheduler: skipping AM brief — weekend")
        elif fire_time.hour == 19 and fire_time.minute < 5:
            if fire_time.weekday() == 6:  # Sunday → weekly review
                send_weekly_review()
            elif fire_time.weekday() < 6:  # Mon–Sat → evening set-up
                send_evening_debrief()
        elif fire_time.hour == 0 and fire_time.minute < 10:
            debriefed_today.clear()
            alerts_fired_today.clear()
            log.info("Cleared daily state")

# ── TELEGRAM HANDLERS ──────────────────────────────────────────────────────

def _process_image_message(message, file_id: str, mime_type: str = "image/jpeg"):
    """Shared logic for photo and image-document messages."""
    chat_id = message.chat.id
    try:
        bot.send_chat_action(chat_id, "typing")
        file_info = bot.get_file(file_id)
        file_data = bot.download_file(file_info.file_path)
        b64       = base64.b64encode(file_data).decode("utf-8")
        caption   = (message.caption or "").strip()

        meal_label = _meal_label_from_time()

        # Explicit food caption → direct to save_food_log
        if re.match(r"^(food|meal|eat|ate|lunch|dinner|breakfast|snack)\s*[:：]?", caption, re.IGNORECASE):
            data = save_food_log(caption, image_b64=b64, mime_type=mime_type)
            if data:
                reply = (
                    f"🍽 *Logged ({data.get('description','meal')})*\n"
                    f"~{data.get('calories_kcal',0)} kcal · "
                    f"{data.get('protein_g',0):.0f}g protein · "
                    f"{data.get('carbs_g',0):.0f}g carbs · "
                    f"{data.get('fat_g',0):.0f}g fat"
                )
                send_md(chat_id, reply, reply_to=message)
            else:
                bot.reply_to(message, "⚠️ Couldn't log meal — try again.")
            return

        # No food keyword — use general vision but instruct Claude to detect food
        # and append a FOOD_LOG block if it is food
        food_instruction = (
            f"\n\nNUTRITION DETECTION: It is currently {meal_label} time. "
            "If this image contains food or drink, append at the very end of your response:\n"
            'FOOD_LOG: {"kcal": <int>, "protein_g": <float>, "carbs_g": <float>, "fat_g": <float>, "description": "<meal label>"}\n'
            "If it is not food, do not append anything."
        )
        prompt = (caption if caption else "What is this? Analyse it as my running coach.") + food_instruction

        history = get_history(chat_id)
        vision_msg = {
            "role": "user",
            "content": [
                {"type": "image", "source": {"type": "base64", "media_type": mime_type, "data": b64}},
                {"type": "text",  "text": prompt},
            ],
        }
        response = claude.messages.create(
            model="claude-sonnet-4-6", max_tokens=1000,
            system=build_system_prompt(),
            messages=history + [vision_msg],
        )
        raw_reply = response.content[0].text

        # Handle plan updates (match PLAN_UPDATE: or PLANUPDATE: without underscore)
        for date_str, label in re.findall(r"PLAN_?UPDATE:\s*(\d{4}-\d{2}-\d{2})\s*\|\s*(.+?)(?:\n|$)", raw_reply):
            try:
                _save_week_plan([{"day_date": date_str.strip(), "session_label": label.strip()}])
            except Exception as pe:
                log.error(f"Plan update (photo) error: {pe}")

        # Auto-save food if Claude detected food and appended FOOD_LOG block
        food_match = re.search(r"FOOD_LOG:\s*(\{.+?\})", raw_reply)
        food_logged_msg = ""
        if food_match:
            try:
                fd = json.loads(food_match.group(1))
                today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                supabase.table("nutrition_logs").insert({
                    "date":          today_str,
                    "description":   fd.get("description", "meal from photo"),
                    "calories_kcal": int(fd.get("kcal") or fd.get("calories_kcal") or 0),
                    "protein_g":     float(fd.get("protein_g") or 0),
                    "carbs_g":       float(fd.get("carbs_g") or 0),
                    "fat_g":         float(fd.get("fat_g") or 0),
                }).execute()
                food_logged_msg = (
                    f"\n\n🍽 *Auto-logged*: {fd.get('description','meal')} — "
                    f"~{fd.get('kcal') or fd.get('calories_kcal',0)} kcal · "
                    f"{fd.get('protein_g',0):.0f}g protein"
                )
                log.info(f"Auto food log from photo: {fd.get('description')}")
            except Exception as fe:
                log.error(f"FOOD_LOG parse error: {fe}")

        # Strip structured blocks before sending (catch PLANUPDATE: and PLAN_UPDATE:)
        clean_reply = re.sub(r"\nPLAN_?UPDATE:.*", "", raw_reply)
        clean_reply = re.sub(r"\nFOOD_LOG:.*", "", clean_reply).strip()

        reply = extract_and_save_note(clean_reply, f"photo: {caption[:80] if caption else 'no caption'}")
        add_to_history(chat_id, "user", f"[Photo{': ' + caption if caption else ''}]")
        add_to_history(chat_id, "assistant", reply)
        send_md(chat_id, reply + food_logged_msg, reply_to=message)
    except Exception as e:
        log.error(f"Image handler error: {e}")
        bot.reply_to(message, f"⚠️ Couldn't process image: {e}")


@bot.message_handler(content_types=["photo"])
def handle_photo(message):
    if message.chat.id not in (YOUR_TELEGRAM_ID, GROUP_CHAT_ID):
        return
    # Telegram compresses photos — take largest available resolution
    photo = message.photo[-1]
    _process_image_message(message, photo.file_id, mime_type="image/jpeg")


@bot.message_handler(content_types=["document"])
def handle_document(message):
    """Handles image files sent as documents (uncompressed, e.g. screenshots/PNGs)."""
    if message.chat.id not in (YOUR_TELEGRAM_ID, GROUP_CHAT_ID):
        return
    doc = message.document
    mime = (doc.mime_type or "").lower()
    if mime.startswith("image/"):
        _process_image_message(message, doc.file_id, mime_type=mime)
    # Non-image documents: ignore silently


@bot.message_handler(func=lambda m: True)
def handle_message(message):
    chat_id   = message.chat.id
    if chat_id not in (YOUR_TELEGRAM_ID, GROUP_CHAT_ID):
        bot.reply_to(message, "Unauthorised.")
        return
    user_text = message.text.strip()
    lower     = user_text.lower()

    if lower in ["/start", "/help"]:
        bot.reply_to(message, (
            "👋 *Hey Luke!*\n\n"
            "📋 *Commands*\n"
            "📊 /summary — all data at a glance\n"
            "🟢 /status — readiness + today's session\n"
            "🔄 /sync — sync Polar data\n"
            "☀️ /briefing — morning briefing now\n"
            "🌙 /evening — evening debrief now\n"
            "🏃 /runs — last 10 runs _(or /runs 30)_\n"
            "📈 /splits — km splits for last run\n"
            "💤 /recovery — sleep & HRV\n"
            "📦 /load — weekly training load\n"
            "🔥 /cardio — cardio load trend\n"
            "🧠 /sleepwise — SleepWise alertness\n"
            "❤️ /hr — continuous HR\n"
            "🎯 /goals — target races\n"
            "🔔 /push — check alerts\n"
            "📆 /weekly — weekly review\n"
            "📅 /plan — show this week's plan\n"
            "⚖️ /weight — weight trend (7d / 28d)\n"
            "🍽 /nutrition — today's food log\n"
            "🔁 /resyncphases — backfill structured phase data for recent sessions\n"
            "🗑 /clear — clear conversation\n\n"
            "✏️ *Log data*\n"
            "`/setplan Mon: KB Session A\\nTue: Z2 run 40min\\n...`\n"
            "`goal: Cheltenham Half, 21 Sep 2026, 21.1km, sub 2:00`\n"
            "`checkin: weight 77.5kg, fatigue 6/10, sleep 7/10, mood 8/10`\n"
            "`food: grilled chicken and rice` — or send photo with `food:` caption\n\n"
            "💬 _Or just ask me anything_"
        ), parse_mode="Markdown")
        return

    if lower == "/summary":
        try:
            bot.send_chat_action(chat_id, "typing")
            bot.reply_to(message, format_full_summary(), parse_mode="Markdown")
        except Exception as e: bot.reply_to(message, f"Error: {e}")
        return

    if lower == "/status":
        try:
            bot.send_chat_action(chat_id, "typing")
            bot.reply_to(message, format_status_dashboard(), parse_mode="Markdown")
        except Exception as e: bot.reply_to(message, f"Error: {e}")
        return

    if lower == "/push":
        try:
            bot.reply_to(message, "🔍 Checking for alerts...")
            n = check_and_push_alerts()
            if n == 0: bot.send_message(chat_id, "✅ No alerts — all signals within normal range.")
        except Exception as e: bot.reply_to(message, f"Error: {e}")
        return

    if lower == "/sync":
        bot.reply_to(message, "🔄 Syncing all Polar data...")
        new         = sync_new_polar_exercises()
        sleep_n     = sync_sleep()
        recharge_n  = sync_nightly_recharge()
        activity_n  = sync_daily_activity()
        hr_n        = sync_continuous_hr()
        load_n      = sync_cardio_load()
        sleepwise_n = sync_sleepwise()
        weight_n    = sync_weight_from_polar(days_back=7)
        if new:
            for ex in new:
                bot.send_message(chat_id, format_new_run_notification(ex["data"], ex["id"], ex["splits"]), parse_mode="Markdown")
                threading.Thread(target=send_post_run_debrief, args=(ex["id"],), daemon=True).start()
        else:
            bot.send_message(chat_id, "No new exercises found.")
        parts = []
        if sleep_n:     parts.append(f"😴 {sleep_n} sleep nights")
        if recharge_n:  parts.append(f"⚡ {recharge_n} recharge nights")
        if activity_n:  parts.append(f"👟 {activity_n} activity days")
        if hr_n:        parts.append(f"❤️ {hr_n} HR days")
        if load_n:      parts.append(f"🔥 {load_n} load days")
        if sleepwise_n: parts.append(f"🧠 {sleepwise_n} SleepWise days")
        if weight_n:  parts.append(f"⚖️ {weight_n} weight entries")
        if parts: bot.send_message(chat_id, "✅ Synced: " + "  •  ".join(parts))
        return

    if lower == "/briefing":
        bot.reply_to(message, "⏳ Generating briefing...")
        threading.Thread(target=send_morning_briefing, daemon=True).start()
        return

    if lower == "/evening":
        bot.reply_to(message, "⏳ Generating evening debrief...")
        threading.Thread(target=send_evening_debrief, daemon=True).start()

    if lower == "/weekly":
        bot.reply_to(message, "⏳ Generating weekly review...")
        threading.Thread(target=send_weekly_review, daemon=True).start()
        return

    if lower == "/plan":
        try:
            ws        = _week_monday()
            plan_rows = _get_week_plan(ws)
            today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            if not plan_rows:
                bot.reply_to(message,
                    "📅 No plan set for this week.\n\n"
                    "Set one with `/setplan` followed by your week:\n"
                    "```\n/setplan\nMon: KB Session A\nTue: Z2 run 40min\nWed: KB Session B\nThu: Z2 run 45min\nFri: GOWOD or rest\n```",
                    parse_mode="Markdown")
            else:
                block = _format_week_plan_block(plan_rows, today_str)
                done  = sum(1 for r in plan_rows if r.get("completed"))
                bot.reply_to(message, f"📅 *Week plan — w/c {ws}*\n\n{block}\n\n{done}/{len(plan_rows)} done", parse_mode="Markdown")
        except Exception as e:
            bot.reply_to(message, f"Error: {e}")
        return

    if lower.startswith("/setplan"):
        try:
            plan_text = user_text[len("/setplan"):].strip()
            if not plan_text:
                bot.reply_to(message,
                    "Send your plan after /setplan, e.g.:\n```\n/setplan\nMon: KB Session A\nTue: Z2 run 40min\nWed: KB Session B\nThu: Z2 run 45min\nFri: GOWOD or rest\n```",
                    parse_mode="Markdown")
                return
            ws      = _week_monday()
            entries = _parse_plan_text(plan_text, ws)
            if not entries:
                bot.reply_to(message, "⚠️ Couldn't parse any days. Format: `Mon: session`, `Tue: session` etc.")
                return
            _save_week_plan(entries)
            today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            plan_rows = _get_week_plan(ws)
            block     = _format_week_plan_block(plan_rows, today_str)
            bot.reply_to(message, f"✅ *Week plan saved*\n\n{block}", parse_mode="Markdown")
        except Exception as e:
            bot.reply_to(message, f"Error: {e}")
        return

    if lower == "/splits":
        try:
            ex = get_latest_run_with_splits()
            if not ex: bot.reply_to(message, "No runs with splits found."); return
            splits  = supabase.table("polar_km_splits").select("km_number,pace_display,hr_avg,hr_max,power_avg,cadence_avg").eq("exercise_id", ex["polar_exercise_id"]).order("lap_number").execute()
            header  = f"{fmt_date(ex['date'])} — {(ex.get('distance_meters') or 0)/1000:.1f}km {ex.get('sport','')}"
            bot.reply_to(message, format_splits_table(splits.data, header), parse_mode="Markdown")
        except Exception as e: bot.reply_to(message, f"Error: {e}")
        return

    if lower.startswith("/runs"):
        try:
            parts = user_text.split()
            limit = min(int(parts[1]) if len(parts) > 1 else 10, 100)
            runs  = supabase.table("polar_exercises").select("date,sport,distance_meters,duration_seconds,avg_heart_rate,max_heart_rate,avg_power,avg_cadence,training_load,source").order("date", desc=True).limit(limit).execute()
            bot.reply_to(message, format_run_list(runs.data), parse_mode="Markdown")
        except Exception as e: bot.reply_to(message, f"Error: {e}")
        return

    if lower == "/recovery":
        try:
            sleep = supabase.table("polar_sleep").select("date,total_sleep_seconds,sleep_score,rem_seconds,deep_sleep_seconds,avg_hrv").order("date", desc=True).limit(7).execute()
            hrv   = supabase.table("polar_hrv").select("date,recharge_status,ans_charge,sleep_charge,hrv_avg,hrv_rmssd").order("date", desc=True).limit(1).execute()
            bot.reply_to(message, format_recovery_dashboard(sleep.data, hrv.data), parse_mode="Markdown")
        except Exception as e: bot.reply_to(message, f"Error: {e}")
        return

    if lower == "/load":
        try:
            now             = datetime.now(timezone.utc)
            week_start      = (now - timedelta(days=now.weekday())).strftime("%Y-%m-%d")
            last_week_start = (now - timedelta(days=now.weekday()+7)).strftime("%Y-%m-%d")
            this_week = supabase.table("polar_exercises").select("training_load,distance_meters,date,sport").gte("date", week_start).order("date", desc=True).execute()
            last_week = supabase.table("polar_exercises").select("training_load,distance_meters,date,sport").gte("date", last_week_start).lt("date", week_start).execute()
            def sum_load(rows): return sum(r.get("training_load") or 0 for r in rows)
            def sum_km(rows):   return sum((r.get("distance_meters") or 0)/1000 for r in rows)
            lines = ["📈 *Weekly Training Load*\n", f"*This week:*  {sum_km(this_week.data):.1f}km  •  Load {sum_load(this_week.data):.0f}  •  {len(this_week.data)} sessions"]
            for r in this_week.data:
                dist = (r.get("distance_meters") or 0)/1000
                load = f"  Load {r['training_load']:.0f}" if r.get("training_load") else ""
                lines.append(f"  {sport_emoji(r.get('sport',''))} {fmt_date(r['date'])}  {dist:.1f}km{load}")
            lines.append(f"\n*Last week:*  {sum_km(last_week.data):.1f}km  •  Load {sum_load(last_week.data):.0f}  •  {len(last_week.data)} sessions")
            bot.reply_to(message, "\n".join(lines), parse_mode="Markdown")
        except Exception as e: bot.reply_to(message, f"Error: {e}")
        return

    if lower == "/cardio":
        try:
            cl = supabase.table("polar_cardio_load").select("date,cardio_load,cardio_load_status,cardio_load_ratio,strain,tolerance").order("date", desc=True).limit(14).execute()
            bot.reply_to(message, format_cardio_load_dashboard(cl.data), parse_mode="Markdown")
        except Exception as e: bot.reply_to(message, f"Error: {e}")
        return

    if lower == "/sleepwise":
        try:
            sw = supabase.table("polar_sleepwise").select("date,grade,grade_classification,sleep_inertia,circadian_bedtime_start,circadian_bedtime_end").order("date", desc=True).limit(7).execute()
            bot.reply_to(message, format_sleepwise_dashboard(sw.data), parse_mode="Markdown")
        except Exception as e: bot.reply_to(message, f"Error: {e}")
        return

    if lower == "/hr":
        try:
            hr = supabase.table("polar_continuous_hr").select("date,avg_hr,min_hr,max_hr").order("date", desc=True).limit(7).execute()
            bot.reply_to(message, format_hr_dashboard(hr.data), parse_mode="Markdown")
        except Exception as e: bot.reply_to(message, f"Error: {e}")
        return

    if lower == "/goals":
        try:
            goals = supabase.table("goals").select("race_name,race_date,distance_km,target_time,priority,notes").eq("active", True).order("race_date").execute()
            bot.reply_to(message, format_goals(goals.data), parse_mode="Markdown")
        except Exception as e: bot.reply_to(message, f"Error: {e}")
        return

    if lower == "/debugfit":
        bot.reply_to(message, "🔍 Scanning recent exercises for phase data...")
        try:
            exs = supabase.table("polar_exercises").select("polar_exercise_id,date,distance_meters,raw_json").order("date", desc=True).limit(5).execute().data or []
            if not exs:
                bot.reply_to(message, "No exercises found.")
                return
            for ex_row in exs:
                ex_id = ex_row["polar_exercise_id"]
                # Check exercise JSON for name/title/phase hints
                raw = json.loads(ex_row.get("raw_json") or "{}")
                api_name = raw.get("name") or raw.get("title") or raw.get("sport_title") or ""
                has_laps_api = "laps" in raw or "phases" in raw
                r = requests.get(f"{POLAR_BASE}/exercises/{ex_id}/fit", headers={"Authorization": f"Bearer {POLAR_ACCESS_TOKEN}", "Accept": "application/octet-stream"})
                if not r.ok:
                    bot.reply_to(message, f"{ex_id} ({ex_row['date'][:10]}): FIT {r.status_code}")
                    continue
                if not fitparse:
                    bot.reply_to(message, "fitparse not available.")
                    return
                fitfile = fitparse.FitFile(io.BytesIO(r.content))
                # Show all message types present in this FIT
                all_msg_types = {m.name for m in fitfile.get_messages()}
                api_keys = sorted(raw.keys()) if raw else []
                lap_lines = [f"Ex {ex_id} {ex_row['date'][:10]} | name={api_name!r} | api_laps={has_laps_api}",
                             f"  FIT msgs: {sorted(all_msg_types)}",
                             f"  API keys: {api_keys}"]
                lap_num = 0
                for record in fitfile.get_messages("lap"):
                    data = {}
                    for d in record:
                        prefix = "dev:" if getattr(d, "is_developer_field", False) else ""
                        data[prefix + d.name] = d.value
                    keep = {k: v for k, v in data.items() if v is not None and k not in ("timestamp","start_time","message_index")}
                    intensity = keep.pop("intensity", None)
                    trigger   = keep.pop("lap_trigger", None)
                    dur       = keep.pop("total_elapsed_time", None) or keep.pop("total_timer_time", None)
                    dist      = keep.pop("total_distance", None)
                    extras    = {k: v for k, v in keep.items() if "sport" in k or "event" in k or "dev:" in k or "phase" in k or "type" in k}
                    lap_lines.append(f"  L{lap_num+1}: int={intensity!r} trig={trigger!r} {dur}s/{dist}m | {extras}")
                    lap_num += 1
                    if lap_num >= 12: break
                # Check for workout_step messages (structured workout definitions)
                ws_num = 0
                for record in fitfile.get_messages("workout_step"):
                    data = {d.name: d.value for d in record if d.value is not None}
                    lap_lines.append(f"  WS{ws_num+1}: {data}")
                    ws_num += 1
                    if ws_num >= 10: break
                if ws_num == 0:
                    lap_lines.append("  WS: none")
                # Check segment_lap messages
                sl_num = 0
                for record in fitfile.get_messages("segment_lap"):
                    data = {d.name: d.value for d in record if d.value is not None}
                    lap_lines.append(f"  SL{sl_num+1}: {data}")
                    sl_num += 1
                    if sl_num >= 5: break
                send_md(chat_id, "\n".join(lap_lines))
            bot.reply_to(message, "Done.")
        except Exception as e:
            bot.reply_to(message, f"Error: {e}")
        return

    if lower == "/weighttest":
        bot.reply_to(message, "🔍 Probing Polar weight endpoints...")
        try:
            h = {**polar_headers(), "Accept": "application/json"}
            results = []

            # v3 endpoints
            v3_urls = [
                f"{POLAR_BASE}/users/{POLAR_USER_ID}/physical-information",
                f"{POLAR_BASE}/users/physical-information",
                f"{POLAR_BASE}/users/{POLAR_USER_ID}",
            ]
            for url in v3_urls:
                r = requests.get(url, headers=h, timeout=15)
                snippet = r.text[:500] if r.text else "(empty)"
                label = url.replace(POLAR_BASE, "v3")
                results.append(f"`{r.status_code}` {label}\n{snippet}")

            # v4 calendar endpoints
            date_from = (datetime.now(timezone.utc).date() - timedelta(days=7)).strftime("%Y-%m-%d")
            date_to   = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            v4_urls = [
                f"{POLAR_V4_BASE}/users/{POLAR_USER_ID}/calendar?features=WEIGHT&from={date_from}&to={date_to}",
                f"{POLAR_V4_BASE}/users/{POLAR_USER_ID}/calendar?features=WEIGHT,PHYSICAL_INFORMATION&from={date_from}&to={date_to}",
            ]
            for url in v4_urls:
                r = requests.get(url, headers=h, timeout=15)
                snippet = r.text[:500] if r.text else "(empty)"
                label = url.split("?")[1]
                results.append(f"`{r.status_code}` v4 {label}\n{snippet}")

            for chunk in results:
                send_md(chat_id, chunk)
        except Exception as e:
            bot.reply_to(message, f"Error: {e}")
        return

    if lower == "/weight":
        try:
            wt = _weight_trend()
            if not wt:
                bot.reply_to(message, "⚖️ No weight data yet — syncing from Polar each cycle. Check back after the next /sync.")
                return
            lines = [f"⚖️ *Weight trend*\n"]
            lines.append(f"Now: *{wt['current']}kg*")
            if wt.get("avg_7d"):   lines.append(f"7d avg: {wt['avg_7d']}kg")
            if wt.get("avg_28d"):  lines.append(f"28d avg: {wt['avg_28d']}kg")
            if wt.get("trend_7d") is not None:
                d = wt["trend_7d"]
                arrow = "▲" if d > 0.1 else ("▼" if d < -0.1 else "→")
                lines.append(f"7d trend: {arrow} {abs(d):.2f}kg/wk")
            lines.append(f"\n_{wt['n_readings']} readings in last 28 days_")
            if len(wt.get("entries", [])) >= 2:
                lines.append("\n*Recent:*")
                for date_str, kg in wt["entries"][-7:]:
                    lines.append(f"  {date_str}: {kg}kg")
            bot.reply_to(message, "\n".join(lines), parse_mode="Markdown")
        except Exception as e:
            bot.reply_to(message, f"Error: {e}")
        return

    if lower == "/resyncphases":
        bot.reply_to(message, "🔄 Re-scanning recent exercises for structured phase data...")
        try:
            exs = supabase.table("polar_exercises").select("polar_exercise_id,date,distance_meters,phases_json").order("date", desc=True).limit(50).execute().data or []
            updated = 0
            for ex_row in exs:
                ex_id = ex_row["polar_exercise_id"]
                dist_m = ex_row.get("distance_meters")
                session_date = (ex_row.get("date") or "")[:10]
                split_rows, phases = fetch_fit_all(ex_id, session_date, dist_m)
                if phases:
                    supabase.table("polar_exercises").update({"phases_json": json.dumps(phases)}).eq("polar_exercise_id", ex_id).execute()
                    updated += 1
            bot.reply_to(message, f"✅ Found structured phases in {updated}/{len(exs)} recent sessions.")
        except Exception as e:
            bot.reply_to(message, f"Error: {e}")
        return

    if lower == "/nutrition":
        try:
            today_str  = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            rows_today = supabase.table("nutrition_logs").select(
                "calories_kcal,protein_g,carbs_g,fat_g,description,created_at"
            ).eq("date", today_str).order("created_at").execute().data or []
            yesterday  = (datetime.now(timezone.utc).date() - timedelta(days=1)).strftime("%Y-%m-%d")
            rows_yest  = supabase.table("nutrition_logs").select(
                "calories_kcal,protein_g,carbs_g,fat_g,description"
            ).eq("date", yesterday).execute().data or []

            lines = [f"🍽 *Nutrition Log*\n"]
            if rows_today:
                cal = sum(r.get("calories_kcal") or 0 for r in rows_today)
                pro = sum(r.get("protein_g") or 0 for r in rows_today)
                crb = sum(r.get("carbs_g") or 0 for r in rows_today)
                fat = sum(r.get("fat_g") or 0 for r in rows_today)
                lines.append(f"*Today ({today_str})* — {cal} kcal · {pro:.0f}g protein · {crb:.0f}g carbs · {fat:.0f}g fat")
                for r in rows_today:
                    lines.append(f"  · {r.get('description','?')} — {r.get('calories_kcal',0)} kcal")
            else:
                lines.append(f"*Today* — nothing logged yet")

            if rows_yest:
                cal = sum(r.get("calories_kcal") or 0 for r in rows_yest)
                pro = sum(r.get("protein_g") or 0 for r in rows_yest)
                lines.append(f"\n*Yesterday* — {cal} kcal · {pro:.0f}g protein")
                for r in rows_yest:
                    lines.append(f"  · {r.get('description','?')} — {r.get('calories_kcal',0)} kcal")

            # Weight trend alongside nutrition
            wt = _weight_trend()
            if wt:
                w_line = f"⚖️ *Weight*: {wt['current']}kg"
                if wt.get("avg_7d"):  w_line += f" | 7d avg {wt['avg_7d']}kg"
                if wt.get("trend_7d") is not None:
                    d = wt["trend_7d"]
                    arrow = "▲" if d > 0.1 else ("▼" if d < -0.1 else "→")
                    w_line += f" | {arrow} {abs(d):.2f}kg/wk"
                lines.append(f"\n{w_line}")

            lines.append(f"\n_Log a meal: `food: grilled chicken and rice` or send a photo with caption `food:`_")
            bot.reply_to(message, "\n".join(lines), parse_mode="Markdown")
        except Exception as e:
            bot.reply_to(message, f"Error: {e}")
        return

    if lower == "/clear":
        conversation_history[chat_id] = []
        bot.reply_to(message, "Conversation cleared.")
        return

    if re.match(r"^(food|meal|eat|ate|lunch|dinner|breakfast|snack)\s*[:：]", lower):
        bot.send_chat_action(chat_id, "typing")
        data = save_food_log(user_text)
        if data:
            reply = (
                f"🍽 *Logged*: {data.get('description','meal')}\n"
                f"~{data.get('calories_kcal',0)} kcal · "
                f"{data.get('protein_g',0):.0f}g protein · "
                f"{data.get('carbs_g',0):.0f}g carbs · "
                f"{data.get('fat_g',0):.0f}g fat"
            )
            send_md(chat_id, reply, reply_to=message)
        else:
            bot.reply_to(message, "⚠️ Couldn't estimate macros — try again.")
        return

    if re.match(r"^(goal|race|target)\s*[:：]", lower):
        result = save_goal(user_text)
        try:
            bot.reply_to(message, result, parse_mode="Markdown")
        except Exception:
            bot.reply_to(message, result)
        return

    if re.match(r"^(save\s+run|log\s+run|manual\s+run|run\s+log)\s*[:：]", lower):
        bot.reply_to(message, save_manual_run(user_text), parse_mode="Markdown")
        return

    if re.match(r"^(check.?in|checkin|wellness)\s*[:：]", lower):
        bot.reply_to(message, save_wellness_checkin(user_text), parse_mode="Markdown")
        return

    run_limit  = detect_history_request(user_text) or 10
    sleep_days = detect_recovery_window(user_text)

    if any(kw in lower for kw in ["show","list","display","give me","last","all my"]) and ("run" in lower or "session" in lower) and run_limit > 10:
        try:
            runs = supabase.table("polar_exercises").select("date,sport,distance_meters,duration_seconds,avg_heart_rate,max_heart_rate,avg_power,avg_cadence,training_load,source").order("date", desc=True).limit(run_limit).execute()
            bot.reply_to(message, format_run_list(runs.data), parse_mode="Markdown")
        except Exception as e: bot.reply_to(message, f"Error: {e}")
        return

    if any(kw in lower for kw in ["sleep","recovery","recharge","hrv","rest"]) and sleep_days > 7:
        try:
            sleep = supabase.table("polar_sleep").select("date,total_sleep_seconds,sleep_score,rem_seconds,deep_sleep_seconds,avg_hrv").order("date", desc=True).limit(sleep_days).execute()
            hrv   = supabase.table("polar_hrv").select("date,recharge_status,ans_charge,sleep_charge,hrv_avg,hrv_rmssd").order("date", desc=True).limit(1).execute()
            bot.reply_to(message, format_recovery_dashboard(sleep.data, hrv.data), parse_mode="Markdown")
        except Exception as e: bot.reply_to(message, f"Error: {e}")
        return

    try:
        bot.send_chat_action(chat_id, "typing")
        add_to_history(chat_id, "user", user_text)
        response = claude.messages.create(
            model="claude-sonnet-4-6", max_tokens=1000,
            system=build_system_prompt(run_limit=run_limit, sleep_days=sleep_days),
            messages=get_history(chat_id)
        )
        raw_reply = response.content[0].text

        # Persist any plan updates Claude agreed on in this exchange (match PLAN_UPDATE: or PLANUPDATE:)
        plan_updates = re.findall(r"PLAN_?UPDATE:\s*(\d{4}-\d{2}-\d{2})\s*\|\s*(.+?)(?:\n|$)", raw_reply)
        for date_str, label in plan_updates:
            try:
                _save_week_plan([{"day_date": date_str.strip(), "session_label": label.strip()}])
                log.info(f"Plan updated via chat: {date_str} → {label.strip()}")
            except Exception as pe:
                log.error(f"Plan update save error: {pe}")

        # Persist any food logs Claude detected in this exchange
        food_match = re.search(r"FOOD_LOG:\s*(\{.+?\})", raw_reply)
        if food_match:
            try:
                fd = json.loads(food_match.group(1))
                today_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                supabase.table("nutrition_logs").insert({
                    "date":          today_str,
                    "description":   fd.get("description", user_text[:100]),
                    "calories_kcal": int(fd.get("kcal") or fd.get("calories_kcal") or 0),
                    "protein_g":     float(fd.get("protein_g") or 0),
                    "carbs_g":       float(fd.get("carbs_g") or 0),
                    "fat_g":         float(fd.get("fat_g") or 0),
                }).execute()
                log.info(f"Food auto-logged via chat: {fd.get('description')}")
            except Exception as fe:
                log.error(f"FOOD_LOG (chat) parse error: {fe}")

        # Strip structured blocks before sending/storing (catch PLANUPDATE: and PLAN_UPDATE:)
        clean_reply = re.sub(r"\nPLAN_?UPDATE:.*", "", raw_reply)
        clean_reply = re.sub(r"\nFOOD_LOG:.*", "", clean_reply).strip()
        reply = extract_and_save_note(clean_reply, user_text[:100])
        add_to_history(chat_id, "assistant", reply)
        if len(reply) > 4000:
            for i in range(0, len(reply), 4000):
                send_md(chat_id, reply[i:i+4000])
        else:
            send_md(chat_id, reply, reply_to=message)
    except Exception as e:
        log.error(f"Claude error: {e}")
        bot.reply_to(message, f"Error: {e}")

# ── MAIN ───────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    log.info("🏃 Polar Super Coach Bot v8.2 starting...")
    log.info(f"Supabase: {SUPABASE_URL}")
    log.info(f"Polar User: {POLAR_USER_ID}")
    threading.Thread(target=polar_sync_loop, daemon=True).start()
    threading.Thread(target=scheduler_loop, daemon=True).start()
    bot.infinity_polling(interval=1, timeout=30)
