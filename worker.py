import json
import os
import tempfile
from datetime import datetime, timezone
import requests

API_FOOTBALL_KEY = os.environ.get("API_FOOTBALL_KEY", "").strip()
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

STATE_PATH = "data/state.json"
API_BASE = "https://v3.football.api-sports.io"
MAX_DAILY_CALLS = 85  # Safety buffer under the 100/day free cap

# Strict whitelist of reliable Men's & Women's leagues
LEAGUE_WHITELIST = {
    39: ("Premier League", "Men"),
    140: ("La Liga", "Men"),
    135: ("Serie A", "Men"),
    78: ("Bundesliga", "Men"),
    61: ("Ligue 1", "Men"),
    40: ("Championship", "Men"),
    88: ("Eredivisie", "Men"),
    179: ("Scottish Premiership", "Men"),
    301: ("UAE Pro League", "Men"),
    44: ("WSL", "Women"),
    142: ("Liga F", "Women"),
    82: ("Frauen-Bundesliga", "Women"),
}

BANDS = {
    "safe_anchor": (1.30, 1.40),
    "daily_200": (1.90, 2.15),
}


def utc_now():
    return datetime.now(timezone.utc)


def today_str():
    return utc_now().strftime("%Y-%m-%d")


def load_state():
    if not os.path.exists(STATE_PATH):
        return {
            "meta": {"version": "3.0", "last_run_utc": None, "api_calls_today": 0, "api_calls_date": today_str()},
            "slips": {},
            "history": [],
            "cache": {"fixtures_date": None, "fixtures": []},
        }
    with open(STATE_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def save_state(state):
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    state["meta"]["last_run_utc"] = utc_now().isoformat()
    fd, tmp_path = tempfile.mkstemp(dir=os.path.dirname(STATE_PATH), suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp_path, STATE_PATH)


def send_telegram(text):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("Telegram credentials missing; skipping alert.")
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    try:
        r = requests.post(
            url,
            json={"chat_id": TELEGRAM_CHAT_ID, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True},
            timeout=15,
        )
        r.raise_for_status()
    except Exception as e:
        print(f"Telegram send failed: {e}")


def api_get(state, endpoint, params):
    today = today_str()
    if state["meta"].get("api_calls_date") != today:
        state["meta"]["api_calls_date"] = today
        state["meta"]["api_calls_today"] = 0
    if state["meta"]["api_calls_today"] >= MAX_DAILY_CALLS:
        print("Daily API safety cap reached; skipping API call.")
        return None
    headers = {"x-apisports-key": API_FOOTBALL_KEY}
    r = requests.get(f"{API_BASE}/{endpoint}", headers=headers, params=params, timeout=20)
    state["meta"]["api_calls_today"] += 1
    r.raise_for_status()
    return r.json().get("response", [])


def no_vig_probs(odds_list):
    implied = [1.0 / o for o in odds_list if o and o > 1.0]
    total = sum(implied)
    if total <= 0:
        return []
    return [p / total for p in implied]


def fetch_daily_fixtures(state, date_str):
    cache = state.get("cache", {})
    if cache.get("fixtures_date") == date_str and cache.get("fixtures"):
        return cache["fixtures"]
    raw = api_get(state, "fixtures", {"date": date_str})
    if raw is None:
        return []
    filtered = []
    for item in raw:
        lid = item["league"]["id"]
        if lid not in LEAGUE_WHITELIST:
            continue
        lname, gender = LEAGUE_WHITELIST[lid]
        filtered.append({
            "fixture_id": item["fixture"]["id"],
            "date": item["fixture"]["date"],
            "status": item["fixture"]["status"]["short"],
            "league_id": lid,
            "league": lname,
            "gender": gender,
            "home": item["teams"]["home"]["name"],
            "away": item["teams"]["away"]["name"],
        })
    state["cache"] = {"fixtures_date": date_str, "fixtures": filtered}
    return filtered


def call_gemini_select(candidates, recent_stats):
    if not GEMINI_API_KEY or not candidates:
        return None
    url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent?key={GEMINI_API_KEY}"
    prompt = (
        "You are PitchSlip's disciplined football selector. Given candidate fixtures with consensus "
        "no-vig odds for Double Chance (1X/X2) and Over 1.5 Goals, select at most ONE 'safe_anchor' "
        "(odds 1.30-1.40) and ONE 'daily_200' (odds 1.90-2.15). If none fit cleanly, return null for that lane. "
        "Return strict JSON only: "
        '{"safe_anchor": {... or null}, "daily_200": {... or null}}\n\n'
        f"Recent 30d performance: {json.dumps(recent_stats)}\n"
        f"Candidates: {json.dumps(candidates[:20])}"
    )
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"responseMimeType": "application/json", "temperature": 0.2},
    }
    try:
        r = requests.post(url, json=payload, timeout=30)
        r.raise_for_status()
        text = r.json()["candidates"][0]["content"]["parts"][0]["text"]
        return json.loads(text)
    except Exception as e:
        print(f"Gemini selection failed: {e}")
        return None


def main():
    state = load_state()
    today = today_str()
    fixtures = fetch_daily_fixtures(state, today)
    print(f"[{today}] Whitelisted fixtures found: {len(fixtures)} | API calls today: {state['meta'].get('api_calls_today', 0)}")

    # Ensure today's slot exists so the dashboard always sees a clean status
    if today not in state["slips"]:
        state["slips"][today] = {
            "date": today,
            "status": "standby",
            "safe_anchor": None,
            "daily_200": None,
            "candidates": fixtures[:12],
            "note": "Checked whitelisted leagues; awaiting odds window." if fixtures else "No whitelisted fixtures today.",
        }
        send_telegram(
            f"<b>PitchSlip Ready</b> ({today})\n"
            f"Whitelisted fixtures scanned: <b>{len(fixtures)}</b>\n"
            f"API calls today: {state['meta'].get('api_calls_today', 0)}/{MAX_DAILY_CALLS}"
        )

    save_state(state)


if __name__ == "__main__":
    main()
