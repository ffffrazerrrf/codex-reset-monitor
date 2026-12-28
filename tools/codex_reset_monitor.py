#!/usr/bin/env python3
"""Independent, conservative Codex reset watcher for the existing Telegram chat."""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import datetime as dt
import html
import json
import logging
import os
from pathlib import Path
import re
import select
import shutil
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

LOG = logging.getLogger("codex-reset-monitor")
TZ = ZoneInfo("Asia/Kamchatka")
PST = dt.timezone(dt.timedelta(hours=-8), "PST")
CHECK_INTERVAL = 300
DAILY_HOUR = 11
LIMIT_MAX_AGE = dt.timedelta(minutes=15)
CODEX_APP = Path("/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex")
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
        parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo is not None else None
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
    except FileNotFoundError:
        return {"seen": [], "offset": 0, "daily": None, "forecast_key": None,
                "last_check": None, "errors": {}, "snapshot": {}, "seen_posts": []}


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
    """Match two independent landed observations of the same global source post."""
    second = whenreset_events(data.get("whenreset", {}))
    out = []
    for event in data.get("timeline", {}).get("events", []):
        if event.get("group") != "reset" or event.get("banked_grant"):
            continue
        if event.get("announcement_state") != "announced" or event.get("observation_result") != "reset_observed":
            continue
        source = post_link(event.get("url"))
        if not source:
            continue
        match = next((e for e in second if source in {post_link(url) for url in event_sources(e)} and
                      parse_time(e.get("landedAt") or e.get("landed_at")) and
                      "banked" not in str(e.get("type", "")).lower()), None)
        if not match:
            continue
        scope = str(event.get("scope", "")).lower()
        observed_scope = str(match.get("scope", "")).lower()
        # A global event covers service-wide resets, even if a Plus claim is absent.
        if scope not in {"global", "all", "all users"} and observed_scope not in {"global", "all", "all users"}:
            continue
        if scope in {"pro", "pro only", "individual", "banked"} or observed_scope in {"pro", "pro only", "individual", "banked"}:
            continue
        out.append({"id": str(event.get("id") or source), "url": source,
                    "time": match.get("landedAt") or match.get("landed_at"),
                    "plus": plus_scope(" ".join([str(event.get("summary", "")), str(match.get("scope", ""))]))})
    return out


def post_link(url):
    if not isinstance(url, str):
        return None
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return None
    match = re.fullmatch(r"/([A-Za-z0-9_]+)/status/(\d+)/?", parsed.path)
    if parsed.scheme == "https" and parsed.netloc == "x.com" and match:
        return f"https://x.com/{match.group(1).lower()}/status/{match.group(2)}"
    return None


def announced_deadline(forecast):
    signal = forecast.get("official_signal") or {}
    text = str(signal.get("summary", ""))
    match = re.search(r"(?:by|до)\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)\s*PST", text, re.I)
    announced = parse_time(signal.get("at"))
    if not match or not announced or not post_link(signal.get("url")):
        return None
    hour = int(match.group(1))
    minute = int(match.group(2) or 0)
    if not 1 <= hour <= 12 or not 0 <= minute < 60:
        return None
    hour = hour % 12 + (12 if match.group(3).lower() == "pm" else 0)
    local_date = announced.astimezone(PST).date()
    if re.search(r"\btomorrow\b|\bзавтра\b", text, re.I):
        local_date += dt.timedelta(days=1)
    return dt.datetime.combine(local_date, dt.time(hour, minute), PST)


def forecast_window(forecast, now):
    window = forecast.get("time_window") or {}
    try:
        start_hour, end_hour = window["start_hour"], window["end_hour"]
        if type(start_hour) is not int or type(end_hour) is not int:
            return None
        if not 0 <= start_hour < 24 or not 0 <= end_hour < 24 or start_hour == end_hour:
            return None
        zone = ZoneInfo(window["timezone"])
        local = now.astimezone(zone)
        start = dt.datetime.combine(local.date(), dt.time(start_hour), zone)
        end = dt.datetime.combine(local.date(), dt.time(end_hour), zone)
        if end <= start:
            end += dt.timedelta(days=1)
        if local < start and local < end - dt.timedelta(days=1):
            # Overnight window that started yesterday is still running.
            start -= dt.timedelta(days=1)
            end -= dt.timedelta(days=1)
        if local >= end:
            start += dt.timedelta(days=1)
            end += dt.timedelta(days=1)
        return start, end
    except (KeyError, TypeError, ValueError, ZoneInfoNotFoundError):
        return None


def duration(target, now, *, days=False):
    if target is None:
        return "недоступно"
    seconds = (target - now).total_seconds()
    if seconds <= 0:
        return "срок прошёл, требуется повторная проверка"
    minutes = int(seconds + 59) // 60
    hours, minute = divmod(minutes, 60)
    if days:
        day, hour = divmod(hours, 24)
        return f"{day} д {hour} ч {minute:02d} мин"
    return f"{hours} ч {minute:02d} мин"


def normalize_personal_limits(payload, checked_at):
    buckets = payload.get("rateLimitsByLimitId") or {}
    snapshot = buckets.get("codex") or (payload.get("rateLimits") if not buckets else None)
    if not isinstance(snapshot, dict):
        return {"checked_at": checked_at, "windows": {}}
    windows = {}
    for name in ("primary", "secondary"):
        window = snapshot.get(name)
        if not isinstance(window, dict):
            continue
        length = window.get("windowDurationMins")
        used = window.get("usedPercent")
        if length not in (300, 10080) or type(used) is not int or not 0 <= used <= 100:
            continue
        reset = window.get("resetsAt")
        reset_time = None
        if type(reset) is int and reset > 0:
            try:
                reset_time = dt.datetime.fromtimestamp(reset, dt.timezone.utc).isoformat()
            except (ValueError, OverflowError, OSError):
                pass
        windows[str(length)] = {"remaining": 100 - used, "resets_at": reset_time}
    return {"checked_at": checked_at, "windows": windows}


def read_personal_limits(now=utcnow):
    """Only use the authenticated Codex app-server read method; never read auth files."""
    checked_at = now().isoformat()
    unavailable = {"checked_at": checked_at, "windows": {}}
    executable = str(CODEX_APP) if CODEX_APP.is_file() else shutil.which("codex")
    if not executable:
        return unavailable
    proc = None
    try:
        proc = subprocess.Popen([executable, "app-server", "--stdio"], stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
        deadline = time.monotonic() + 12
        buffer = b""

        def write(message):
            proc.stdin.write((json.dumps(message) + "\n").encode())
            proc.stdin.flush()

        def response(request_id):
            nonlocal buffer
            while time.monotonic() < deadline:
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    try:
                        result = json.loads(line)
                    except ValueError:
                        continue
                    if result.get("id") == request_id:
                        return result.get("result")
                wait = max(0, deadline - time.monotonic())
                if not select.select([proc.stdout], [], [], wait)[0]:
                    break
                chunk = os.read(proc.stdout.fileno(), 65536)
                if not chunk:
                    break
                buffer += chunk
            return None

        write({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "clientInfo": {"name": "codex-reset-monitor", "version": "1.1"}}})
        if response(1) is None:
            return unavailable
        write({"jsonrpc": "2.0", "method": "initialized", "params": {}})
        write({"jsonrpc": "2.0", "id": 2, "method": "account/rateLimits/read", "params": None})
        result = response(2)
        if isinstance(result, dict):
            return normalize_personal_limits(result, now().isoformat())
    except (OSError, ValueError, TypeError, subprocess.SubprocessError):
        pass
    finally:
        if proc is not None:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            proc.stdin.close()
            proc.stdout.close()
    return unavailable


def report(data, errors, checked_at, personal=None, now=None):
    now = now or utcnow()
    local = now.astimezone(TZ)
    forecast = data.get("forecast", {})
    events = sorted(confirmed_events(data), key=lambda event: parse_time(event["time"]) or dt.datetime.min.replace(tzinfo=dt.timezone.utc), reverse=True)
    latest = next((event for event in events if parse_time(event["time"]) and parse_time(event["time"]) <= now), None)
    fetched = data.get("_source_fetched_at", {})
    fetched_forecast = parse_time(fetched.get("forecast"))
    fresh_forecast = ("forecast" not in errors and fetched_forecast is not None and
                      dt.timedelta(0) <= now - fetched_forecast <= LIMIT_MAX_AGE)
    signal = forecast.get("official_signal") or {}
    deadline = announced_deadline(forecast) if fresh_forecast else None
    window = forecast_window(forecast, now) if fresh_forecast else None
    status, date, remaining, plus, source = "⚪ неизвестен", "неизвестно", "недоступно", "неизвестно", "нет подтверждённых данных"
    if deadline and deadline > now:
        status = "🟡 анонсирован (по данным трекера; первоисточник не проверен)"
        date = "до " + deadline.astimezone(TZ).strftime("%d.%m.%Y %H:%M")
        remaining = duration(deadline, now, days=True)
        plus = "не подтверждено для этого анонса"
        source = f'<a href="{html.escape(post_link(signal["url"]), quote=True)}">публичное сообщение</a> · Codex Reset (независимый трекер)'
    elif window:
        start, end = window
        status = "🟡 прогноз (ориентировочное окно, не дата сброса)"
        date = f'{start.astimezone(TZ):%d.%m.%Y %H:%M} – {end.astimezone(TZ):%d.%m.%Y %H:%M}'
        remaining = duration(start, now, days=True) + " до начала окна" if start > now else "окно уже началось"
        plus = "не подтверждено для прогноза"
        source = '<a href="https://codex-reset.com/">Codex Reset</a> (независимый прогноз)'
    elif latest:
        status = "🟢 подтверждён (последнее наблюдение двух трекеров)"
        date = shown_time(latest["time"])
        remaining = "событие уже произошло; следующий срок неизвестен"
        plus = latest["plus"]
        source = f'<a href="{html.escape(post_link(latest["url"]), quote=True)}">публичное сообщение</a> · Codex Reset + WhenReset'
    lines = ["<b>📊 CODEX — ЕЖЕДНЕВНАЯ СВОДКА</b>", "━━━━━━━━━━━━━━━━",
             f"📅 {local:%d.%m.%Y, %H:%M} Камчатка (UTC+12)", "",
             "<b>🔄 ГЛОБАЛЬНЫЙ СБРОС</b>", "",
             f"Статус: {html.escape(status)}", f"Дата и время: {html.escape(date)}",
             f"Осталось: {html.escape(remaining)}", f"Подтверждение для Plus: {html.escape(plus)}", f"Источник: {source}"]
    if latest and not status.startswith("🟢"):
        lines.append(f"Последний подтверждённый трекерами: {shown_time(latest['time'])} · {html.escape(latest['plus'])}")
    lines.append(f"Последняя проверка: {shown_time(checked_at)}")
    for name, label in {"timeline": "Codex Reset · история", "forecast": "Codex Reset · прогноз", "whenreset": "WhenReset", "status": "OpenAI Status"}.items():
        stamp = fetched.get(name)
        fetched_time = parse_time(stamp)
        fresh_source = (name not in errors and fetched_time is not None and
                        dt.timedelta(0) <= now - fetched_time <= LIMIT_MAX_AGE)
        lines.append(f"{'🟢' if fresh_source else '🔴'} {label}: {shown_time(stamp)}" +
                     (" (сохранённые данные)" if stamp and not fresh_source else ""))
    lines.extend(["", "━━━━━━━━━━━━━━━━", "<b>📈 ПЕРСОНАЛЬНЫЕ ЛИМИТЫ</b>", ""])
    personal = personal or {}
    personal_stamp = parse_time(personal.get("checked_at"))
    fresh = personal_stamp is not None and dt.timedelta(0) <= now - personal_stamp <= LIMIT_MAX_AGE
    for length, label in ((300, "Пятичасовой лимит"), (10080, "Недельный лимит")):
        item = personal.get("windows", {}).get(str(length), {}) if fresh else {}
        target = parse_time(item.get("resets_at"))
        value = item.get("remaining")
        if target and target <= now:
            value = None
        percent = f"{value}%" if type(value) is int and 0 <= value <= 100 else "недоступно"
        recovery = duration(target, now, days=length == 10080)
        if personal.get("test_hidden"):
            percent = recovery = "скрыто в тесте"
        lines.extend([f"<b>{label}</b>", f"Осталось: {percent}",
                      f"Восстановление через: {recovery}", ""])
    account_source = "скрыты в тесте" if personal.get("test_hidden") else (
        "Codex app-server" if fresh and personal.get("windows") else "недоступны")
    lines.extend([f"Данные аккаунта: {account_source}",
                  f"Последняя проверка: {shown_time(personal.get('checked_at'))}",
                  "━━━━━━━━━━━━━━━━", "🕚 Следующая сводка: завтра в 11:00" if local.hour >= DAILY_HOUR else "🕚 Следующая сводка: сегодня в 11:00"])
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
    return report(data, state.get("errors", {}), state.get("last_check"), state.get("personal"))


def poll_commands(state, token, chat_id):
    result = telegram("getUpdates", {"offset": state.get("offset", 0), "timeout": 0,
                                      "allowed_updates": json.dumps(["message"])}, token)
    for update in result.get("result", []):
        state["offset"] = max(state.get("offset", 0), update["update_id"] + 1)
        message = update.get("message", {})
        if str(message.get("chat", {}).get("id")) != str(chat_id):
            continue
        words = (message.get("text") or "").split(maxsplit=1)
        if not words:
            continue
        command = words[0].split("@", 1)[0]
        if command in ("/reset", "/sources", "/status"):
            send(command_text(command, state), token, chat_id)


def daily_due(state, now):
    local = now.astimezone(TZ)
    return local.hour == DAILY_HOUR and local.minute == 0 and state.get("daily") != local.date().isoformat()


def maybe_send_daily(state, token, chat_id, now, state_path):
    if not daily_due(state, now):
        return
    # Persist the reservation before sending. An ambiguous failure cannot duplicate a notification.
    state["daily"] = now.astimezone(TZ).date().isoformat()
    save_state(state, state_path)
    send(report(state.get("snapshot", {}), state.get("errors", {}), state.get("last_check"),
                state.get("personal"), now), token, chat_id)


def cycle(state, token, chat_id, fetch=fetch_sources, now=utcnow,
          personal_fetch=read_personal_limits, state_path=STATE):
    data, errors = fetch()
    previous = state.get("snapshot", {})
    previous_times = previous.get("_source_fetched_at", {})
    for name in errors:
        if name in previous:
            data[name] = previous[name]
    data.setdefault("_source_fetched_at", {}).update({k: v for k, v in previous_times.items()
                                                       if k not in data.get("_source_fetched_at", {})})
    stamp = now().isoformat()
    state.update(snapshot=data, errors=errors, last_check=stamp, personal=personal_fetch())
    first = not state.get("initialized")
    events = confirmed_events(data)
    seen = state.setdefault("seen", [])
    posts = state.setdefault("seen_posts", [])
    # Migrate IDs from the previous monitor without announcing events already delivered.
    for event in confirmed_events(previous) + events:
        if event["id"] in seen and event["url"] not in posts:
            posts.append(event["url"])
    if first:
        if not {"timeline", "whenreset"}.intersection(errors) and "timeline" in data and "whenreset" in data:
            seen.extend(event["id"] for event in events if event["id"] not in seen)
            posts.extend(event["url"] for event in events if event["url"] not in posts)
            state["initialized"] = True
    elif not {"timeline", "whenreset"}.intersection(errors) and "timeline" in data and "whenreset" in data:
        for event in sorted(events, key=lambda item: parse_time(item["time"])):
            if event["id"] in seen or event["url"] in posts or parse_time(event["time"]) > now():
                continue
            # Reserve both identifiers before the network call for at-most-once delivery.
            seen.append(event["id"])
            posts.append(event["url"])
            save_state(state, state_path)
            send("<b>✅ Подтверждён глобальный сброс Codex</b>\n\n"
                 "Два независимых трекера наблюдают одно событие.\n"
                 f"🕘 {html.escape(shown_time(event['time']))}\n➕ {html.escape(event['plus'])}\n"
                 f"🔗 <a href=\"{html.escape(event['url'], quote=True)}\">Публичное сообщение</a>\n"
                 f"<i>Проверено: {html.escape(shown_time(stamp))}</i>", token, chat_id)
    save_state(state, state_path)


@contextlib.contextmanager
def exclusive_state(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            yield
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def seconds_to_next_check(now):
    # Align to UTC five-minute boundaries; 11:00 in Kamchatka is 23:00 UTC.
    timestamp = now.timestamp()
    return CHECK_INTERVAL - timestamp % CHECK_INTERVAL


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--test", choices=["daily", "reset"], help="send an explicitly labelled test")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--monitor-only", action="store_true", help="record public sources without Telegram or account access")
    args = parser.parse_args()
    if args.monitor_only:
        with exclusive_state(STATE):
            data, errors = fetch_sources()
            save_state({"snapshot": data, "errors": errors, "last_check": utcnow().isoformat()}, STATE)
        print("Public source check complete; Telegram delivery disabled")
        return
    token, chat_id = read_credentials()
    if args.test:
        try:
            if args.test == "daily":
                snapshot, errors = fetch_sources()
                checked = utcnow().isoformat()
                # The demonstration contains public data only. Scheduled reports use the authenticated limits.
                send("<i>ТЕСТ · демонстрация оформления. Личные лимиты в тесте скрыты.</i>\n\n" +
                     report(snapshot, errors, checked, {"test_hidden": True}), token, chat_id)
            else:
                send("<b>ТЕСТ · Уведомление о сбросе</b>\nТестовое сообщение, реальный сброс не подтверждает.\n"
                     f"Проверено: {shown_time(utcnow().isoformat())}", token, chat_id)
        except Exception as exc:
            # No URL or credential-containing exception text reaches the shell.
            raise SystemExit(f"Test delivery failed: {type(exc).__name__}") from None
        print("Telegram accepted test message")
        return
    try:
        with exclusive_state(STATE):
            state = load_state()
            while True:
                try:
                    # At 11:00 send the latest measured snapshot immediately, before network polling.
                    maybe_send_daily(state, token, chat_id, utcnow(), STATE)
                    cycle(state, token, chat_id)
                    poll_commands(state, token, chat_id)
                    save_state(state)
                except Exception as exc:
                    # Never log exception text: HTTP errors can contain the bot token URL.
                    LOG.warning("monitor cycle failed: %s", type(exc).__name__)
                if args.once:
                    break
                time.sleep(seconds_to_next_check(utcnow()))
    except BlockingIOError:
        LOG.info("monitor already running for this state")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    main()
