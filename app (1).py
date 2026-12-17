#!/usr/bin/env python3
"""
Weather Agent - console application (single file, Python 3.9+, standard library only)

Flow
  1. Fetch live weather for the coordinates below from Open-Meteo (no API key).
  2. Verify Groq models (list + live test) and pick the first working one.
  3. Ask the Groq LLM for travel guidance (umbrella, car or bike, clothing, timing).
  4. Build a clean, table-based email and send it through Gmail SMTP.
  5. Run on a precise daily schedule (second-level accuracy).

Setup
  - Edit LATITUDE / LONGITUDE / LOCATION_LABEL / TIMEZONE below.
  - Groq key:   https://console.groq.com/keys
  - Gmail:      enable 2-Step Verification, then create an App Password
                (https://myaccount.google.com/apppasswords). Use that, not your normal password.
  - Provide secrets as environment variables (recommended) or type them when asked:
        GROQ_API_KEY, GMAIL_ADDRESS, GMAIL_APP_PASSWORD

Run
  python app.py                  interactive menu
  python app.py --send-now       build and send one report immediately
  python app.py --schedule       start the scheduler directly
  python app.py --check-models   test all Groq chat models
"""

import argparse
import getpass
import html
import json
import os
import re
import smtplib
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, time as dtime, timedelta, timezone
from email.message import EmailMessage
from email.utils import format_datetime
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
except ImportError:  # Python < 3.9
    ZoneInfo = None

# ----------------------------------------------------------------------------
# CONFIGURATION (edit these)
# ----------------------------------------------------------------------------
LATITUDE = 10.3729          # REPLACE with your exact latitude
LONGITUDE = 78.8213         # REPLACE with your exact longitude
LOCATION_LABEL = "Home"     # Name shown in the email
TIMEZONE = "Asia/Kolkata"   # IANA timezone used for the schedule

SENDER_EMAIL = ""           # Gmail address (or set GMAIL_ADDRESS)
RECIPIENT_EMAIL = ""        # One or more addresses, comma separated
DEFAULT_SCHEDULE = ["07:00:00"]   # Daily send times, HH:MM or HH:MM:SS
PREP_LEAD_SECONDS = 30      # Data is prepared this early so the mail leaves exactly on time

GROQ_PREFERRED_MODELS = [
    "llama-3.3-70b-versatile",
    "openai/gpt-oss-120b",
    "openai/gpt-oss-20b",
    "llama-3.1-8b-instant",
    "meta-llama/llama-4-scout-17b-16e-instruct",
    "qwen/qwen3-32b",
]

# ----------------------------------------------------------------------------
# CONSTANTS AND STATE
# ----------------------------------------------------------------------------
OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
OPEN_METEO_AQ_URL = "https://air-quality-api.open-meteo.com/v1/air-quality"
GROQ_BASE = "https://api.groq.com/openai/v1"
SMTP_HOST, SMTP_PORT = "smtp.gmail.com", 465
USER_AGENT = "WeatherAgent/1.0 (console; python-urllib)"
SETTINGS_FILE = Path(__file__).resolve().with_name("weather_agent_settings.json")
NON_CHAT_HINTS = ("whisper", "tts", "guard", "orpheus", "playai", "embed", "safeguard", "transcribe")

STATE = {
    "schedule": list(DEFAULT_SCHEDULE),
    "recipient": RECIPIENT_EMAIL,
    "sender": os.environ.get("GMAIL_ADDRESS", SENDER_EMAIL),
    "model": None,
    "available": None,
}
_SECRETS = {}

WMO = {
    0: "Clear sky", 1: "Mainly clear", 2: "Partly cloudy", 3: "Overcast",
    45: "Fog", 48: "Rime fog", 51: "Light drizzle", 53: "Moderate drizzle", 55: "Dense drizzle",
    56: "Freezing drizzle", 57: "Heavy freezing drizzle", 61: "Slight rain", 63: "Moderate rain",
    65: "Heavy rain", 66: "Freezing rain", 67: "Heavy freezing rain", 71: "Slight snow",
    73: "Moderate snow", 75: "Heavy snow", 77: "Snow grains", 80: "Slight rain showers",
    81: "Moderate rain showers", 82: "Violent rain showers", 85: "Slight snow showers",
    86: "Heavy snow showers", 95: "Thunderstorm", 96: "Thunderstorm with hail",
    99: "Severe thunderstorm with hail",
}


def make_tz():
    if ZoneInfo is not None:
        try:
            return ZoneInfo(TIMEZONE)
        except Exception:
            pass
    if TIMEZONE == "Asia/Kolkata":
        return timezone(timedelta(hours=5, minutes=30), "IST")
    return datetime.now().astimezone().tzinfo


TZ = make_tz()


def now():
    return datetime.now(TZ)


def log(msg):
    print(f"[{now():%H:%M:%S}] {msg}", flush=True)


def fmt(v, unit="", nd=0):
    if v is None:
        return "n/a"
    try:
        return f"{float(v):.{nd}f}{unit}"
    except (TypeError, ValueError):
        return f"{v}{unit}"


def wmo(code):
    try:
        return WMO.get(int(code), f"Code {code}")
    except (TypeError, ValueError):
        return "n/a"


def strip_emoji(text):
    return re.sub(r"[\U00010000-\U0010ffff\u2600-\u27bf\u2b00-\u2bff\ufe0f]", "", str(text)).strip()


# ----------------------------------------------------------------------------
# SETTINGS PERSISTENCE (no passwords are ever stored)
# ----------------------------------------------------------------------------
def load_settings():
    try:
        data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return
    if isinstance(data.get("schedule"), list) and data["schedule"]:
        STATE["schedule"] = data["schedule"]
    if data.get("recipient"):
        STATE["recipient"] = data["recipient"]
    if data.get("sender") and not os.environ.get("GMAIL_ADDRESS"):
        STATE["sender"] = data["sender"]


def save_settings():
    data = {"schedule": STATE["schedule"], "recipient": STATE["recipient"], "sender": STATE["sender"]}
    try:
        SETTINGS_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")
    except Exception as exc:
        print(f"Could not save settings: {exc}")


def get_secret(env_name, prompt):
    value = os.environ.get(env_name) or _SECRETS.get(env_name)
    if not value:
        value = getpass.getpass(prompt).strip()
        _SECRETS[env_name] = value
    return value


def ensure_sender():
    if not STATE["sender"]:
        STATE["sender"] = input("Sender Gmail address: ").strip()
        save_settings()
    return STATE["sender"]


def ensure_recipient():
    if not STATE["recipient"]:
        STATE["recipient"] = input("Recipient email(s), comma separated: ").strip()
        save_settings()
    return STATE["recipient"]


# ----------------------------------------------------------------------------
# HTTP HELPER
# ----------------------------------------------------------------------------
class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(f"HTTP {status}: {message}")
        self.status = status


def http_json(url, method="GET", headers=None, body=None, timeout=30, retries=1):
    hdrs = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    hdrs.update(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            text = exc.read().decode("utf-8", "replace")[:300]
            try:
                text = json.loads(text)["error"]["message"]
            except Exception:
                pass
            last = ApiError(exc.code, text)
            if exc.code < 500 and exc.code != 429:
                raise last
        except Exception as exc:
            last = ApiError(0, str(exc))
        if attempt < retries - 1:
            time.sleep(2 * (attempt + 1))
    raise last


# ----------------------------------------------------------------------------
# WEATHER (Open-Meteo)
# ----------------------------------------------------------------------------
def fetch_weather():
    params = {
        "latitude": LATITUDE,
        "longitude": LONGITUDE,
        "current": "temperature_2m,relative_humidity_2m,apparent_temperature,precipitation,weather_code,"
                   "cloud_cover,wind_speed_10m,wind_gusts_10m,is_day",
        "hourly": "temperature_2m,apparent_temperature,precipitation_probability,precipitation,"
                  "weather_code,wind_speed_10m,uv_index",
        "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_sum,"
                 "precipitation_probability_max,sunrise,sunset,uv_index_max,wind_speed_10m_max",
        "timezone": "auto",
        "forecast_days": 2,
    }
    data = http_json(OPEN_METEO_URL + "?" + urllib.parse.urlencode(params), retries=3)
    aq = None
    try:
        aq_params = {"latitude": LATITUDE, "longitude": LONGITUDE, "current": "us_aqi,pm2_5", "timezone": "auto"}
        aq = http_json(OPEN_METEO_AQ_URL + "?" + urllib.parse.urlencode(aq_params), retries=2).get("current")
    except Exception:
        aq = None
    return summarize_weather(data, aq)


def summarize_weather(data, aq):
    cur, daily, hourly = data["current"], data["daily"], data["hourly"]
    start_key = cur["time"][:13] + ":00"
    idx = next((i for i, t in enumerate(hourly["time"]) if t >= start_key), 0)
    hours = []
    for i in range(idx, min(idx + 12, len(hourly["time"]))):
        hours.append({
            "time": hourly["time"][i][11:16],
            "condition": wmo(hourly["weather_code"][i]),
            "code": hourly["weather_code"][i],
            "temp_c": hourly["temperature_2m"][i],
            "feels_c": hourly["apparent_temperature"][i],
            "rain_prob_pct": hourly["precipitation_probability"][i],
            "rain_mm": hourly["precipitation"][i],
            "wind_kmh": hourly["wind_speed_10m"][i],
            "uv_index": hourly["uv_index"][i],
        })
    return {
        "location": LOCATION_LABEL,
        "latitude": data.get("latitude"),
        "longitude": data.get("longitude"),
        "elevation_m": data.get("elevation"),
        "observed_at": cur["time"].replace("T", " "),
        "current": {
            "condition": wmo(cur["weather_code"]),
            "code": cur["weather_code"],
            "temp_c": cur["temperature_2m"],
            "feels_c": cur["apparent_temperature"],
            "humidity_pct": cur["relative_humidity_2m"],
            "rain_mm": cur["precipitation"],
            "cloud_pct": cur["cloud_cover"],
            "wind_kmh": cur["wind_speed_10m"],
            "wind_gusts_kmh": cur["wind_gusts_10m"],
            "is_day": bool(cur.get("is_day")),
        },
        "today": {
            "condition": wmo(daily["weather_code"][0]),
            "temp_max_c": daily["temperature_2m_max"][0],
            "temp_min_c": daily["temperature_2m_min"][0],
            "rain_total_mm": daily["precipitation_sum"][0],
            "rain_prob_max_pct": daily["precipitation_probability_max"][0],
            "uv_index_max": daily["uv_index_max"][0],
            "wind_max_kmh": daily["wind_speed_10m_max"][0],
            "sunrise": daily["sunrise"][0][11:16],
            "sunset": daily["sunset"][0][11:16],
        },
        "air_quality": {"us_aqi": aq.get("us_aqi"), "pm2_5": aq.get("pm2_5")} if aq else None,
        "next_hours": hours,
    }


def print_table(headers, rows):
    cols = list(zip(*([headers] + [[str(c) for c in r] for r in rows])))
    widths = [max(len(c) for c in col) for col in cols]
    line = "+-" + "-+-".join("-" * w for w in widths) + "-+"
    print(line)
    print("| " + " | ".join(h.ljust(w) for h, w in zip(headers, widths)) + " |")
    print(line)
    for r in rows:
        print("| " + " | ".join(str(c).ljust(w) for c, w in zip(r, widths)) + " |")
    print(line)


def show_weather(w):
    c, t = w["current"], w["today"]
    print(f"\nLocation: {w['location']}  ({fmt(w['latitude'], nd=4)}, {fmt(w['longitude'], nd=4)})  "
          f"Observed: {w['observed_at']}")
    aq = w["air_quality"]
    print_table(["Parameter", "Value"], [
        ["Condition", c["condition"]],
        ["Temperature", fmt(c["temp_c"], " C", 1) + "  (feels " + fmt(c["feels_c"], " C", 1) + ")"],
        ["Humidity", fmt(c["humidity_pct"], " %")],
        ["Wind", fmt(c["wind_kmh"], " km/h", 1) + "  (gusts " + fmt(c["wind_gusts_kmh"], " km/h", 1) + ")"],
        ["Rain now", fmt(c["rain_mm"], " mm", 1)],
        ["Cloud cover", fmt(c["cloud_pct"], " %")],
        ["Air quality (US AQI)", fmt(aq["us_aqi"]) if aq else "n/a"],
        ["Today min / max", fmt(t["temp_min_c"], " C", 1) + " / " + fmt(t["temp_max_c"], " C", 1)],
        ["Today rain chance / total", fmt(t["rain_prob_max_pct"], " %") + " / " + fmt(t["rain_total_mm"], " mm", 1)],
        ["UV index (max)", fmt(t["uv_index_max"], nd=1)],
        ["Sunrise / Sunset", f"{t['sunrise']} / {t['sunset']}"],
    ])
    print("\nNext hours")
    print_table(["Time", "Condition", "Temp C", "Rain %", "Rain mm", "Wind km/h"],
                [[h["time"], h["condition"], fmt(h["temp_c"], nd=1), fmt(h["rain_prob_pct"]),
                  fmt(h["rain_mm"], nd=1), fmt(h["wind_kmh"], nd=1)] for h in w["next_hours"]])


# ----------------------------------------------------------------------------
# GROQ LLM
# ----------------------------------------------------------------------------
def groq_headers(key):
    return {"Authorization": f"Bearer {key}"}


def groq_key():
    return get_secret("GROQ_API_KEY", "Groq API key (hidden): ")


def list_chat_models(key, refresh=False):
    if STATE["available"] is None or refresh:
        data = http_json(GROQ_BASE + "/models", headers=groq_headers(key), retries=2)
        ids = sorted(m["id"] for m in data.get("data", []) if m.get("active", True))
        STATE["available"] = [i for i in ids if not any(h in i.lower() for h in NON_CHAT_HINTS)]
    return STATE["available"]


def ordered_candidates(key):
    avail = list_chat_models(key)
    first = [m for m in GROQ_PREFERRED_MODELS if m in avail]
    return first + [m for m in avail if m not in first]


def groq_chat(key, model, messages, json_mode=False, max_tokens=900):
    payload = {"model": model, "messages": messages, "temperature": 0.2, "max_tokens": max_tokens}
    if json_mode:
        payload["response_format"] = {"type": "json_object"}
    try:
        resp = http_json(GROQ_BASE + "/chat/completions", "POST", groq_headers(key), payload, timeout=60)
    except ApiError as exc:
        if json_mode and exc.status == 400:   # model may not support JSON mode
            payload.pop("response_format")
            resp = http_json(GROQ_BASE + "/chat/completions", "POST", groq_headers(key), payload, timeout=60)
        else:
            raise
    return resp["choices"][0]["message"]["content"] or ""


def test_model(key, model):
    started = time.monotonic()
    try:
        out = groq_chat(key, model, [{"role": "user", "content": "Reply with the single word OK."}], max_tokens=16)
        return True, f"{(time.monotonic() - started) * 1000:.0f} ms", out.strip()[:20]
    except Exception as exc:
        return False, "-", str(exc)[:70]


def check_models(show=True):
    key = groq_key()
    models = ordered_candidates(key)
    rows, first_ok = [], None
    for m in models:
        ok, latency, note = test_model(key, m)
        rows.append([m, "WORKING" if ok else "FAILED", latency, note])
        if show:
            log(f"{m}: {'working' if ok else 'failed'}")
        if ok and first_ok is None:
            first_ok = m
    if show:
        print()
        print_table(["Model", "Status", "Latency", "Note"], rows)
        print(f"\nSelected model: {first_ok or 'none'}")
    if first_ok:
        STATE["model"] = first_ok
    return first_ok


def pick_model(key, exclude=()):
    for m in ordered_candidates(key):
        if m in exclude:
            continue
        ok, _, note = test_model(key, m)
        log(f"Model test {m}: {'ok' if ok else 'failed (' + note + ')'}")
        if ok:
            STATE["model"] = m
            return m
    return None


SYSTEM_PROMPT = (
    "You are a careful weather-to-travel assistant. Use ONLY the weather data given. "
    "Write plain professional text: no emojis, no markdown, no exclamation marks. Be concise and specific, "
    "with numbers where useful. Guidance rules: carry an umbrella if any hour in the next 12 has rain "
    "probability of 40 percent or more, or any rain amount above 0.2 mm; recommend car over bike for "
    "thunderstorms, heavy rain, gusts above 40 km/h or poor visibility; bike is fine in dry, moderate wind. "
    "Mention heat, UV or air quality only when they matter. "
    "Return ONE JSON object with exactly these keys: "
    '"headline" (string, max 12 words), "outlook" (string, 2 to 3 sentences), '
    '"umbrella" ({"needed": "Yes" | "No" | "Carry as precaution", "reason": string}), '
    '"transport" ({"recommended": "Car" | "Bike" | "Car or bike", "reason": string, '
    '"prepare": [up to 4 short strings, vehicle or trip preparation items]}), '
    '"clothing" (string), "best_time_to_go_out" (string, a time window with reason), '
    '"health_and_comfort" (string), "precautions" ([up to 4 short strings]).'
)


def parse_json(text):
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()
    text = re.sub(r"^```(?:json)?|```$", "", text, flags=re.M).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text, re.S)
        if not match:
            raise
        return json.loads(match.group(0))


def normalize_advice(d):
    def s(x, default="n/a"):
        x = strip_emoji(x) if x not in (None, "") else ""
        return x or default

    def lst(x):
        return [strip_emoji(i) for i in x if i] if isinstance(x, list) else []

    u = d.get("umbrella") if isinstance(d.get("umbrella"), dict) else {}
    t = d.get("transport") if isinstance(d.get("transport"), dict) else {}
    return {
        "headline": s(d.get("headline")),
        "outlook": s(d.get("outlook")),
        "umbrella": {"needed": s(u.get("needed")), "reason": s(u.get("reason"))},
        "transport": {"recommended": s(t.get("recommended")), "reason": s(t.get("reason")),
                      "prepare": lst(t.get("prepare"))},
        "clothing": s(d.get("clothing")),
        "best_time_to_go_out": s(d.get("best_time_to_go_out")),
        "health_and_comfort": s(d.get("health_and_comfort")),
        "precautions": lst(d.get("precautions")),
    }


def rule_based_advice(w):
    hrs, c, t = w["next_hours"], w["current"], w["today"]
    max_prob = max([h["rain_prob_pct"] or 0 for h in hrs] or [0])
    rain_mm = sum(h["rain_mm"] or 0 for h in hrs)
    storm = any((h["code"] or 0) >= 95 for h in hrs)
    gust = c["wind_gusts_kmh"] or 0
    wet = max_prob >= 40 or rain_mm > 0.2
    car = storm or gust > 40 or rain_mm > 5
    dry = [h for h in hrs if (h["rain_prob_pct"] or 0) < 20 and (h["rain_mm"] or 0) < 0.1]
    return normalize_advice({
        "headline": f"{c['condition']}, {fmt(c['temp_c'], ' C')} now",
        "outlook": f"Today ranges {fmt(t['temp_min_c'], ' C')} to {fmt(t['temp_max_c'], ' C')} with a peak rain "
                   f"chance of {fmt(t['rain_prob_max_pct'], ' %')}.",
        "umbrella": {"needed": "Yes" if wet else "No",
                     "reason": f"Highest rain probability in the next 12 hours is {max_prob} percent."},
        "transport": {"recommended": "Car" if car else "Car or bike" if wet else "Bike",
                      "reason": "Storm, strong gusts or heavy rain expected." if car else
                                "Conditions are manageable." if not wet else "Light rain possible; keep rain cover handy.",
                      "prepare": ["Check tyre pressure and lights"] + (["Carry a rain cover"] if wet else [])},
        "clothing": "Light breathable clothing." if (c["temp_c"] or 0) >= 26 else "Normal everyday clothing.",
        "best_time_to_go_out": (f"Around {dry[0]['time']} (lowest rain risk)." if dry else "No clear dry window."),
        "health_and_comfort": f"UV index peaks at {fmt(t['uv_index_max'], nd=1)}; stay hydrated.",
        "precautions": ["Avoid open areas during thunderstorms"] if storm else [],
    })


def generate_advice(weather):
    """Return (advice, source_label). Falls back across models, then to rule-based advice."""
    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": "Weather data (JSON):\n" + json.dumps(weather, separators=(",", ":"))},
    ]
    try:
        key = groq_key()
        tried = set()
        while True:
            model = STATE["model"] if STATE["model"] and STATE["model"] not in tried else pick_model(key, tried)
            if not model:
                raise RuntimeError("no working Groq model available")
            try:
                log(f"Requesting guidance from Groq model: {model}")
                advice = normalize_advice(parse_json(groq_chat(key, model, messages, json_mode=True)))
                STATE["model"] = model
                return advice, f"Groq ({model})"
            except Exception as exc:
                log(f"Model {model} failed: {exc}")
                tried.add(model)
                STATE["model"] = None
    except Exception as exc:
        log(f"LLM unavailable ({exc}); using rule-based guidance")
        return rule_based_advice(weather), "Rule-based fallback"


def show_advice(a, source):
    print(f"\nGuidance source: {source}\n{a['headline']}\n{a['outlook']}\n")
    print_table(["Item", "Recommendation", "Details"], [
        ["Umbrella", a["umbrella"]["needed"], a["umbrella"]["reason"]],
        ["Transport", a["transport"]["recommended"], a["transport"]["reason"]],
        ["Clothing", "", a["clothing"]],
        ["Best time to go out", "", a["best_time_to_go_out"]],
        ["Health and comfort", "", a["health_and_comfort"]],
    ])
    checklist = a["transport"]["prepare"] + a["precautions"]
    if checklist:
        print("\nChecklist: " + "; ".join(checklist))


# ----------------------------------------------------------------------------
# EMAIL
# ----------------------------------------------------------------------------
E = html.escape
TD = "padding:7px 10px;border:1px solid #d6d6d6;font-size:13px;color:#222222;vertical-align:top;"
TH = TD + "background:#f1f1f1;font-weight:bold;text-align:left;"


def h_section(title):
    return (f'<h3 style="margin:24px 0 8px 0;font-size:14px;font-weight:bold;color:#222222;'
            f'border-bottom:1px solid #cfcfcf;padding-bottom:4px;">{E(title)}</h3>')


def h_table(headers, rows, key_value=False):
    out = ['<table role="presentation" width="100%" cellspacing="0" cellpadding="0" '
           'style="border-collapse:collapse;width:100%;">']
    if headers:
        out.append("<tr>" + "".join(f'<th style="{TH}">{E(h)}</th>' for h in headers) + "</tr>")
    for r in rows:
        cells = []
        for i, c in enumerate(r):
            style = TD + ("background:#f7f7f7;font-weight:bold;width:32%;" if key_value and i == 0 else "")
            cells.append(f'<td style="{style}">{E(str(c))}</td>')
        out.append("<tr>" + "".join(cells) + "</tr>")
    out.append("</table>")
    return "".join(out)


def build_email(w, a, source):
    c, t, aq = w["current"], w["today"], w["air_quality"]
    stamp = now().strftime("%A, %d %B %Y, %H:%M")
    subject = f"Weather and Travel Brief - {w['location']} - {now():%d %b %Y}"

    current_rows = [
        ["Condition", c["condition"]],
        ["Temperature", f"{fmt(c['temp_c'], ' C', 1)} (feels like {fmt(c['feels_c'], ' C', 1)})"],
        ["Humidity", fmt(c["humidity_pct"], " %")],
        ["Wind", f"{fmt(c['wind_kmh'], ' km/h', 1)} (gusts {fmt(c['wind_gusts_kmh'], ' km/h', 1)})"],
        ["Cloud cover", fmt(c["cloud_pct"], " %")],
        ["Air quality (US AQI)", fmt(aq["us_aqi"]) if aq else "n/a"],
    ]
    today_rows = [
        ["Minimum / maximum", f"{fmt(t['temp_min_c'], ' C', 1)} / {fmt(t['temp_max_c'], ' C', 1)}"],
        ["Rain chance / total", f"{fmt(t['rain_prob_max_pct'], ' %')} / {fmt(t['rain_total_mm'], ' mm', 1)}"],
        ["Peak UV index", fmt(t["uv_index_max"], nd=1)],
        ["Sunrise / sunset", f"{t['sunrise']} / {t['sunset']}"],
    ]
    hour_rows = [[h["time"], h["condition"], fmt(h["temp_c"], " C", 1), fmt(h["rain_prob_pct"], " %"),
                  fmt(h["rain_mm"], " mm", 1), fmt(h["wind_kmh"], " km/h")] for h in w["next_hours"]]
    guide_rows = [
        ["Umbrella", a["umbrella"]["needed"], a["umbrella"]["reason"]],
        ["Transport", a["transport"]["recommended"], a["transport"]["reason"]],
        ["Clothing", "-", a["clothing"]],
        ["Best time to go out", "-", a["best_time_to_go_out"]],
        ["Health and comfort", "-", a["health_and_comfort"]],
    ]
    checklist = a["transport"]["prepare"] + a["precautions"]

    body = [
        '<div style="font-family:Arial,Helvetica,sans-serif;max-width:680px;margin:0 auto;color:#222222;">',
        '<table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="border-collapse:collapse;">'
        f'<tr><td style="padding:0 0 10px 0;border-bottom:2px solid #555555;">'
        f'<div style="font-size:20px;font-weight:bold;color:#222222;">Weather and Travel Brief</div>'
        f'<div style="font-size:13px;color:#555555;padding-top:4px;">{E(w["location"])} '
        f'({fmt(w["latitude"], nd=4)}, {fmt(w["longitude"], nd=4)}) &nbsp;|&nbsp; {E(stamp)}</div></td></tr></table>',
        h_section("Summary"),
        f'<p style="margin:0 0 4px 0;font-size:14px;font-weight:bold;">{E(a["headline"])}</p>',
        f'<p style="margin:0;font-size:13px;line-height:1.5;">{E(a["outlook"])}</p>',
        h_section("Travel Guidance"),
        h_table(["Item", "Recommendation", "Details"], guide_rows),
    ]
    if checklist:
        body += [h_section("Preparation Checklist"), h_table(None, [[str(i + 1), x] for i, x in enumerate(checklist)])]
    body += [
        h_section("Current Conditions"), h_table(None, current_rows, key_value=True),
        h_section("Today"), h_table(None, today_rows, key_value=True),
        h_section("Next 12 Hours"), h_table(["Time", "Condition", "Temp", "Rain chance", "Rain", "Wind"], hour_rows),
        f'<p style="margin:24px 0 0 0;font-size:11px;color:#666666;line-height:1.5;">'
        f'Weather data: Open-Meteo. Guidance: {E(source)}. Observation time: {E(w["observed_at"])}. '
        f'This is an automated message.</p>',
        "</div>",
    ]
    html_body = ('<html><body style="margin:0;padding:16px;background:#ffffff;">' + "".join(body) + "</body></html>")

    lines = [f"WEATHER AND TRAVEL BRIEF - {w['location']} - {stamp}", "", a["headline"], a["outlook"], "",
             "TRAVEL GUIDANCE"]
    for item, rec, det in guide_rows:
        lines.append(f"  {item}: {rec + ' - ' if rec != '-' else ''}{det}")
    if checklist:
        lines += ["", "CHECKLIST"] + [f"  {i + 1}. {x}" for i, x in enumerate(checklist)]
    lines += ["", "CURRENT CONDITIONS"] + [f"  {k}: {v}" for k, v in current_rows]
    lines += ["", "TODAY"] + [f"  {k}: {v}" for k, v in today_rows]
    lines += ["", "NEXT 12 HOURS"] + ["  " + " | ".join(r) for r in hour_rows]
    lines += ["", f"Weather data: Open-Meteo. Guidance: {source}."]
    return subject, "\n".join(lines), html_body


def build_message(subject, text, html_body):
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = f"Weather Agent <{STATE['sender']}>"
    msg["To"] = ", ".join(r.strip() for r in STATE["recipient"].split(",") if r.strip())
    msg.set_content(text)
    msg.add_alternative(html_body, subtype="html")
    return msg


def smtp_password():
    return get_secret("GMAIL_APP_PASSWORD", "Gmail App Password (hidden): ").replace(" ", "")


def open_smtp():
    sender = ensure_sender()
    server = smtplib.SMTP_SSL(SMTP_HOST, SMTP_PORT, context=ssl.create_default_context(), timeout=30)
    server.login(sender, smtp_password())
    return server


# ----------------------------------------------------------------------------
# JOB: fetch -> advise -> compose -> (wait for exact time) -> send
# ----------------------------------------------------------------------------
def wait_until(target, label=None):
    while True:
        remaining = (target - now()).total_seconds()
        if remaining <= 0:
            break
        if label and remaining > 1:
            h, rem = divmod(int(remaining), 3600)
            m, s = divmod(rem, 60)
            sys.stdout.write(f"\r{label} in {h:02d}:{m:02d}:{s:02d}   ")
            sys.stdout.flush()
        if remaining > 2:
            time.sleep(min(remaining - 1.5, 1.0))
        elif remaining > 0.02:
            time.sleep(remaining / 2)
        else:
            time.sleep(0.0005)
    if label:
        sys.stdout.write("\r" + " " * 72 + "\r")
        sys.stdout.flush()


def run_job(target=None):
    """Build and send one report. If target is given, the mail leaves exactly at that time."""
    ensure_recipient()
    ensure_sender()
    try:
        log("Fetching weather from Open-Meteo")
        weather = fetch_weather()
        log(f"Weather received: {weather['current']['condition']}, {fmt(weather['current']['temp_c'], ' C', 1)}")
        advice, source = generate_advice(weather)
        subject, text, html_body = build_email(weather, advice, source)
        log("Opening SMTP session")
        server = open_smtp()
    except Exception as exc:
        log(f"Preparation failed: {exc}")
        return False

    if target:
        if (now() - target).total_seconds() > 1:
            log("Preparation ran past the scheduled time; sending immediately")
        else:
            wait_until(target, f"Sending at {target:%H:%M:%S}")
    msg = build_message(subject, text, html_body)
    msg["Date"] = format_datetime(now())
    try:
        try:
            server.send_message(msg)
        except smtplib.SMTPServerDisconnected:
            log("SMTP session dropped; reconnecting")
            server = open_smtp()
            server.send_message(msg)
        sent = now()
        server.quit()
    except Exception as exc:
        log(f"Send failed: {exc}")
        return False
    if target:
        log(f"Email sent at {sent:%H:%M:%S.%f}"[:-3] + f" (offset {(sent - target).total_seconds() * 1000:+.0f} ms from schedule)")
    else:
        log(f"Email sent to {STATE['recipient']}")
    return True


# ----------------------------------------------------------------------------
# SCHEDULER
# ----------------------------------------------------------------------------
def normalize_time(value):
    m = re.fullmatch(r"(\d{1,2}):(\d{2})(?::(\d{2}))?", value.strip())
    if not m:
        return None
    h, mi, s = int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)
    if h > 23 or mi > 59 or s > 59:
        return None
    return f"{h:02d}:{mi:02d}:{s:02d}"


def next_occurrence(times, after):
    best = None
    for tstr in times:
        h, m, s = map(int, tstr.split(":"))
        for add_days in (0, 1):
            cand = datetime.combine(after.date() + timedelta(days=add_days), dtime(h, m, s), tzinfo=TZ)
            if cand > after:
                if best is None or cand < best:
                    best = cand
                break
    return best


def preflight():
    print("\nPreflight checks")
    ok = True
    try:
        fetch_weather()
        print("  Open-Meteo ............ OK")
    except Exception as exc:
        print(f"  Open-Meteo ............ FAILED ({exc})")
        ok = False
    try:
        model = STATE["model"] or check_models(show=False)
        print(f"  Groq model ............ {'OK (' + model + ')' if model else 'FAILED (will use rule-based fallback)'}")
    except Exception as exc:
        print(f"  Groq .................. FAILED ({exc}); rule-based fallback will be used")
    try:
        ensure_sender()
        ensure_recipient()
        open_smtp().quit()
        print("  Gmail SMTP login ...... OK")
    except Exception as exc:
        print(f"  Gmail SMTP login ...... FAILED ({exc})")
        ok = False
    if not STATE["schedule"]:
        print("  Schedule .............. EMPTY")
        ok = False
    else:
        print("  Schedule .............. " + ", ".join(sorted(STATE["schedule"])))
    return ok


def run_scheduler(skip_preflight=False):
    if not skip_preflight and not preflight():
        if input("\nSome checks failed. Start anyway? [y/N]: ").strip().lower() != "y":
            return
    print("\nScheduler running. Press Ctrl+C to stop.\n")
    last_target = now()
    try:
        while True:
            after = max(now(), last_target)
            target = next_occurrence(STATE["schedule"], after)
            prep_at = target - timedelta(seconds=PREP_LEAD_SECONDS)
            log(f"Next email: {target:%a %d %b %Y %H:%M:%S}")
            wait_until(prep_at, f"Preparing report for {target:%H:%M:%S}")
            run_job(target)
            last_target = target
    except KeyboardInterrupt:
        print("\nScheduler stopped.")


# ----------------------------------------------------------------------------
# MENUS
# ----------------------------------------------------------------------------
def manage_schedule():
    while True:
        times = sorted(STATE["schedule"])
        print("\nSchedule (daily, " + str(TIMEZONE) + ")")
        if times:
            print_table(["#", "Time"], [[i + 1, t] for i, t in enumerate(times)])
        else:
            print("  (empty)")
        print("  [A] Add time   [R] Remove time   [B] Back")
        choice = input("Choice: ").strip().lower()
        if choice == "a":
            norm = normalize_time(input("Time as HH:MM or HH:MM:SS (24h): "))
            if not norm:
                print("Invalid time.")
            elif norm in STATE["schedule"]:
                print("Already scheduled.")
            else:
                STATE["schedule"].append(norm)
                save_settings()
                print(f"Added {norm}.")
        elif choice == "r" and times:
            sel = input("Number to remove: ").strip()
            if sel.isdigit() and 1 <= int(sel) <= len(times):
                STATE["schedule"].remove(times[int(sel) - 1])
                save_settings()
                print("Removed.")
            else:
                print("Invalid number.")
        elif choice == "b":
            return


def settings_menu():
    while True:
        print("\nSettings")
        print_table(["Setting", "Value"], [
            ["Location", f"{LOCATION_LABEL} ({LATITUDE}, {LONGITUDE}) - edit in app.py"],
            ["Timezone", str(TIMEZONE)],
            ["Sender", STATE["sender"] or "(not set)"],
            ["Recipient", STATE["recipient"] or "(not set)"],
            ["Groq model", STATE["model"] or "(auto-detect)"],
        ])
        print("  [1] Change sender   [2] Change recipient   [3] Test Gmail login   [B] Back")
        choice = input("Choice: ").strip().lower()
        if choice == "1":
            STATE["sender"] = input("Sender Gmail address: ").strip()
            _SECRETS.pop("GMAIL_APP_PASSWORD", None)
            save_settings()
        elif choice == "2":
            STATE["recipient"] = input("Recipient email(s), comma separated: ").strip()
            save_settings()
        elif choice == "3":
            try:
                open_smtp().quit()
                print("Gmail login OK.")
            except Exception as exc:
                print(f"Gmail login failed: {exc}")
        elif choice == "b":
            return


def safe(fn, *args):
    try:
        return fn(*args)
    except KeyboardInterrupt:
        print("\nCancelled.")
    except Exception as exc:
        print(f"Error: {exc}")


def menu():
    while True:
        print("\n" + "=" * 56)
        print(" WEATHER AGENT")
        print(f" {LOCATION_LABEL}  |  {LATITUDE}, {LONGITUDE}  |  {now():%d %b %Y %H:%M:%S}")
        print("=" * 56)
        print(" 1  View live weather")
        print(" 2  Preview travel guidance")
        print(" 3  Check Groq models")
        print(" 4  Send report email now")
        print(" 5  Manage schedule")
        print(" 6  Start scheduler")
        print(" 7  Settings")
        print(" 8  Preflight check")
        print(" 0  Exit")
        choice = input("\nSelect an option: ").strip()
        if choice == "1":
            safe(lambda: show_weather(fetch_weather()))
        elif choice == "2":
            def preview():
                w = fetch_weather()
                show_weather(w)
                advice, source = generate_advice(w)
                show_advice(advice, source)
            safe(preview)
        elif choice == "3":
            safe(check_models)
        elif choice == "4":
            safe(run_job)
        elif choice == "5":
            manage_schedule()
        elif choice == "6":
            safe(run_scheduler)
        elif choice == "7":
            settings_menu()
        elif choice == "8":
            safe(preflight)
        elif choice == "0":
            print("Goodbye.")
            return
        else:
            print("Please choose a number from the menu.")


def main():
    parser = argparse.ArgumentParser(description="Weather agent (console)")
    parser.add_argument("--send-now", action="store_true", help="build and send one report immediately")
    parser.add_argument("--schedule", action="store_true", help="start the scheduler directly")
    parser.add_argument("--check-models", action="store_true", help="test all Groq chat models")
    args = parser.parse_args()
    load_settings()
    try:
        if args.check_models:
            check_models()
        elif args.send_now:
            sys.exit(0 if run_job() else 1)
        elif args.schedule:
            run_scheduler()
        else:
            menu()
    except KeyboardInterrupt:
        print("\nExited.")


if __name__ == "__main__":
    main()
