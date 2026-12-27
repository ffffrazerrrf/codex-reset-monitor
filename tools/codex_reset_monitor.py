#!/usr/bin/env python3
"""Independent, conservative Codex reset watcher for the existing Telegram chat."""
from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import logging
import os
from pathlib import Path
import random
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

LOG = logging.getLogger("codex-reset-monitor")
TZ = ZoneInfo("Asia/Kamchatka")
PST = ZoneInfo("America/Los_Angeles")
ROOT = Path(__file__).resolve().parent.parent
CONFIG = Path.home() / ".config/codex-notify"
STATE = Path(os.environ.get("CODEX_RESET_STATE", ROOT / ".local/codex-reset-state.json"))
USER_AGENT = "LostCity-CodexResetMonitor/1.0 (private Telegram notifier)"
SOURCES = {
    "openai_help": "https://help.openai.com/en/articles/20001498-how-resets-work-in-codex",
    "openai_status": "https://status.openai.com/api/v2/incidents.json",
    "tracker": "https://codex-reset.com/",
    "whenreset": "https://whenreset.dev/codex",
}
URLS = {
    "timeline": "https://codex-reset.com/api/timeline",
    "forecast": "https://codex-reset.com/api/forecast",
    "whenreset": "https://data.whenreset.dev/resets.json",
    "status": SOURCES["openai_status"],
}


def utcnow():
    return dt.datetime.now(dt.timezone.utc)


def parse_time(value):
    try:
        return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None


def shown_time(value):
    t = parse_time(value)
    return t.astimezone(TZ).strftime("%d.%m %H:%M Камчатка") if t else "неизвестно"


def request_json(url, *, token=None, data=None, timeout=15):
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        data = urllib.parse.urlencode(data).encode()
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as response:
        if response.status == 429:
            raise RuntimeError("rate limited")
        return json.load(response)


def read_credentials():
    # Identical paths to the existing notify.sh. Never print these values.
    return (CONFIG / "token").read_text().strip(), (CONFIG / "chat_id").read_text().strip()


def telegram(method, payload, token):
    return request_json(f"https://api.telegram.org/bot{token}/{method}", data=payload)


def send(text, token, chat_id):
    result = telegram("sendMessage", {"chat_id": chat_id, "text": text,
                                       "parse_mode": "HTML",
                                       "disable_web_page_preview": "true"}, token)
    if not result.get("ok"):
        raise RuntimeError("Telegram rejected message")


def load_state(path=STATE):
    try:
        return json.loads(path.read_text())
    except (FileNotFoundError, ValueError):
        return {"seen": [], "offset": 0, "daily": None, "forecast_key": None,
                "last_check": None, "errors": {}, "snapshot": {}}


def save_state(state, path=STATE):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2))
    os.chmod(tmp, 0o600)
    tmp.replace(path)


def fetch_sources(fetch=request_json):
    result, errors = {}, {}
    fetched = {}
    for name, url in URLS.items():
        try:
            result[name] = fetch(url)
            fetched[name] = utcnow().isoformat()
        except (OSError, ValueError, RuntimeError) as exc:
            errors[name] = type(exc).__name__
    result["_source_fetched_at"] = fetched
    return result, errors


def whenreset_events(payload):
    events = payload.get("events", [])
    if isinstance(events, dict):
        events = events.get("codex", [])
    return [e for e in events if isinstance(e, dict) and
            str(e.get("platform", e.get("service", "codex"))).lower() == "codex"]


def event_sources(event):
    sources = event.get("sources") or []
    return [x.get("url") if isinstance(x, dict) else x for x in sources]


def plus_scope(text):
    text = (text or "").lower()
    if re.search(r"\bpro\s+(only|users)\b|only\s+pro", text):
        return "Plus не подтверждён"
    if re.search(r"\bplus\b", text):
        return "Plus подтверждён"
    if re.search(r"all users|every(?:one|body)|global", text):
        return "Plus не подтверждён"
    return "Применимость к Plus неизвестна"


def confirmed_events(data):
    """Require a landed observation from two independent trackers for one source post."""
    second = whenreset_events(data.get("whenreset", {}))
    out = []
    for event in data.get("timeline", {}).get("events", []):
        if event.get("group") != "reset" or event.get("banked_grant"):
            continue
        if event.get("announcement_state") != "announced":
            continue
        if event.get("observation_result") != "reset_observed":
            continue
        source = event.get("url", "")
        if not source.startswith("https://x.com/"):
            continue
        match = next((e for e in second if source in event_sources(e) and
                      (e.get("landedAt") or e.get("landed_at")) and
                      "banked" not in str(e.get("type", "")).lower()), None)
        if match:
            out.append({"id": str(event.get("id")), "url": source,
                        "time": match.get("landedAt") or match.get("landed_at"),
                        "plus": plus_scope(" ".join([str(event.get("summary", "")),
                                                  str(match.get("scope", ""))]))})
    return out


def forecast_key(data):
    f = data.get("forecast", {})
    p = f.get("probabilities", {})
    signal = f.get("official_signal") or {}
    # Avoid a message for each small numerical fluctuation.
    return json.dumps([round((p.get("rounded_24h") or 0) / 10) * 10,
                       round((p.get("rounded_48h") or 0) / 10) * 10,
                       signal.get("tweet_id"), signal.get("signal_tier")])


def probability_bar(value, width=12):
    try:
        n = max(0, min(width, round(float(value) / 100 * width)))
        return "█" * n + "░" * (width - n)
    except (TypeError, ValueError):
        return "░" * width


def announced_deadline(forecast):
    signal = forecast.get("official_signal") or {}
    text = str(signal.get("summary", ""))
    match = re.search(r"(?:by|до)\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)\s*PST", text, re.I)
    if not match or not signal.get("at"):
        return None
    announced = parse_time(signal["at"])
    if not announced:
        return None
    hour = int(match.group(1)) % 12 + (12 if match.group(3).lower() == "pm" else 0)
    minute = int(match.group(2) or 0)
    local_date = announced.astimezone(PST).date()
    if re.search(r"\btomorrow\b|\bзавтра\b", text, re.I):
        local_date += dt.timedelta(days=1)
    return dt.datetime.combine(local_date, dt.time(hour, minute), PST).astimezone(TZ)


def report(data, errors, checked_at):
    f = data.get("forecast", {})
    p = f.get("probabilities", {})
    confirmed = confirmed_events(data)
    latest = confirmed[0] if confirmed else None
    signal = f.get("official_signal") or {}
    lines = ["<b>CODEX MONITOR</b>", "━━━━━━━━━━━━━━━━", ""]
    window = f.get("time_window") or {}
    official_deadline = announced_deadline(f)
    if official_deadline or window.get("start_hour") is not None:
        now = parse_time(checked_at) or utcnow()
        local = now.astimezone(TZ)
        target = official_deadline or local.replace(hour=int(window["start_hour"]), minute=0, second=0, microsecond=0)
        if target <= local:
            target += dt.timedelta(days=1)
        remaining = target - local
        status = "СБРОС АНОНСИРОВАН" if official_deadline else "СЛЕДУЮЩЕЕ ВОЗМОЖНОЕ ОКНО"
        prefix = "До " if official_deadline else ""
        lines.append(f"<b>{status}</b>\n<b>{prefix}{target.strftime('%d.%m')} {target.strftime('%H:%M')}</b> по Камчатке\n"
                     f"Осталось {remaining.days}д {remaining.seconds//3600:02d}ч {(remaining.seconds//60)%60:02d}м")
    else:
        lines.append("<b>ВРЕМЯ СЛЕДУЮЩЕГО СБРОСА</b>\nПрогноз отсутствует")
    if p and not official_deadline:
        lines.append(f"\n24 ЧАСА  {probability_bar(p.get('rounded_24h'))}  {p.get('rounded_24h')}%\n"
                     f"48 ЧАСОВ {probability_bar(p.get('rounded_48h'))}  {p.get('rounded_48h')}%")
    elif not official_deadline:
        lines.append("\n24 ЧАСА  ░░░░░░░░░░░░  нет данных\n48 ЧАСОВ ░░░░░░░░░░░░  нет данных")
    elif (f.get("official_signal") or {}).get("url"):
        lines.append(f"\nПервоисточник: <a href=\"{signal['url']}\">официальный анонс</a>")
    lines.append("\n━━━━━━━━━━━━━━━━")
    lines.append("Последний известный сброс: " +
              (f"{shown_time(latest['time'])}" if latest else
              "нет достоверных данных"))
    plus_confirmed = bool(latest and latest.get("plus") == "Plus подтверждён")
    lines.append("Сброс для Plus: " + ("подтверждён" if plus_confirmed else "не подтверждён"))
    labels = {"openai_help": "OpenAI Help", "openai_status": "OpenAI Status", "tracker": "Codex Reset", "whenreset": "WhenReset"}
    fetched = data.get("_source_fetched_at", {})
    status = "".join("🟢" if name in data and name not in errors else "🔴" for name in labels)
    lines.append(f"Источники: {status} {sum(name in data and name not in errors for name in labels)}/4")
    for name, label in labels.items():
        if name in errors:
            lines.append(f"{label}: устаревшие сохранённые данные")
        elif name in fetched:
            lines.append(f"{label}: получен {html.escape(shown_time(fetched[name]))}")
    freshness = "свежие данные" if not errors else f"сохранённые данные на {shown_time(checked_at)}"
    lines.append(f"Актуальность данных: {html.escape(freshness)}")
    lines.append(f"Обновлено: {html.escape(shown_time(checked_at))}")
    lines.append("⚠️ Анонс не означает фактическое восстановление лимитов.")
    if errors:
        lines.append("Недоступны: " + ", ".join(html.escape(x) for x in errors))
    return "\n".join(lines)


def command_text(command, state):
    data = state.get("snapshot", {})
    if command == "/sources":
        names = {"openai_help": "Справка OpenAI", "openai_status": "Статус OpenAI", "tracker": "Трекер сбросов", "whenreset": "История сбросов"}
        return ("<b>Источники</b>\n\n" + "\n".join(f"• <a href=\"{v}\">{names[k]}</a>" for k, v in SOURCES.items()) +
                "\n\nOpenAI Status показывает сбои, а не сброс квоты. Прогнозы не являются гарантией.")
    if command == "/status":
        return (f"<b>📡 Статус монитора</b>\n\n"
                f"Состояние: {'🟢 работает' if state.get('last_check') else '🔴 ещё не проверял'}\n"
                f"Последняя проверка: {html.escape(shown_time(state.get('last_check')))}\n"
                f"Ошибки: {html.escape(', '.join(state.get('errors', {})) or 'нет')}\n"
                "Интервал: 5 минут · сводка: 11:00 Asia/Kamchatka")
    return report(data, state.get("errors", {}), state.get("last_check"))


def poll_commands(state, token, chat_id):
    result = telegram("getUpdates", {"offset": state.get("offset", 0), "timeout": 0,
                                      "allowed_updates": json.dumps(["message"])}, token)
    for update in result.get("result", []):
        state["offset"] = max(state.get("offset", 0), update["update_id"] + 1)
        message = update.get("message", {})
        if str(message.get("chat", {}).get("id")) != str(chat_id):
            continue
        command = (message.get("text") or "").split(maxsplit=1)[0].split("@", 1)[0]
        if command in ("/reset", "/sources", "/status"):
            send(command_text(command, state), token, chat_id)


def cycle(state, token, chat_id, fetch=fetch_sources, now=utcnow):
    data, errors = fetch()
    previous = state.get("snapshot", {})
    previous_times = previous.get("_source_fetched_at", {})
    for name in errors:
        if name in previous:
            data[name] = previous[name]
    data.setdefault("_source_fetched_at", {}).update({k: v for k, v in previous_times.items()
                                                       if k not in data.get("_source_fetched_at", {})})
    stamp = now().isoformat()
    state.update(snapshot=data, errors=errors, last_check=stamp)
    first = not state.get("initialized")
    events = confirmed_events(data)
    if first:
        state["seen"] = [e["id"] for e in events]
        state["forecast_key"] = forecast_key(data)
        state["initialized"] = True
    else:
        for event in reversed(events):
            if event["id"] not in state["seen"]:
                send("<b>✅ Подтверждён сброс Codex</b>\n\n"
                     "Два независимых трекера наблюдают одно событие.\n"
                     f"🕘 {html.escape(shown_time(event['time']))}\n➕ {html.escape(event['plus'])}\n"
                     f"🔗 <a href=\"{event['url']}\">Оригинальное сообщение</a>\n"
                     f"<i>Проверено: {html.escape(shown_time(stamp))}</i>", token, chat_id)
                state["seen"].append(event["id"])
                save_state(state)
        key = forecast_key(data)
        if data.get("forecast") and key != state.get("forecast_key"):
            send("Прогноз сброса изменился. Это оценка, а не объявленный срок.\n\n" +
                 report(data, errors, stamp), token, chat_id)
            state["forecast_key"] = key
        deadline = announced_deadline(data.get("forecast", {}))
        overdue_key = (data.get("forecast", {}).get("official_signal") or {}).get("tweet_id")
        if deadline and deadline < now() and not events and overdue_key != state.get("overdue_key"):
            send("<b>⚠️ Подтверждение не получено</b>\n\n"
                 "Анонсированный срок прошёл, но фактическое восстановление лимитов не подтверждено.\n"
                 "Мониторинг продолжается.", token, chat_id)
            state["overdue_key"] = overdue_key
    local = now().astimezone(TZ)
    day = local.date().isoformat()
    if local.hour >= 11 and state.get("daily") != day:
        send("Ежедневная сводка 11:00 Asia/Kamchatka\n\n" + report(data, errors, stamp), token, chat_id)
        state["daily"] = day
    state["seen"] = state["seen"][-200:]
    save_state(state)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--test", choices=["daily", "reset"], help="send an explicitly labelled test")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    token, chat_id = read_credentials()
    state = load_state()
    if args.test:
        label = "Ежедневная сводка" if args.test == "daily" else "Уведомление о сбросе"
        if args.test == "daily":
            snapshot, errors = fetch_sources()
            checked = utcnow().isoformat()
            send("[ТЕСТ] " + report(snapshot, errors, checked), token, chat_id)
        else:
            send(f"[ТЕСТ] {label}. Тестовые данные, реального сброса не подтверждает.\n"
                 f"Проверено: {shown_time(utcnow().isoformat())}\nИсточники: " +
                 " | ".join(SOURCES.values()), token, chat_id)
        return
    while True:
        try:
            cycle(state, token, chat_id)
            poll_commands(state, token, chat_id)
            save_state(state)
        except Exception as exc:
            # Never log exception text: HTTP errors may contain a bot token URL.
            LOG.warning("monitor cycle failed: %s", type(exc).__name__)
        if args.once:
            break
        time.sleep(300 + random.uniform(0, 5))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    main()
