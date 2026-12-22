#!/usr/bin/env python3
"""
Volcano Teide — Cable Car Two Way Ticket (Product ID 46) monitor for GitHub Actions.
Checks availability for >= MIN_TICKETS in the SAME time slot and alerts via Telegram.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

API_BASE = "https://api.volcanoteide.com"
PRODUCT_ID = 46  # Cable Car Two Way Ticket (From €43.00)
PRODUCT_NAME = "Cable Car Two Way Ticket"
BOOKING_URL = "https://www.volcanoteide.com/en/booking/experience/48"
API_KEY = "volcano"


def iter_months(start: dt.date, end: dt.date) -> list[str]:
    months: list[str] = []
    y, m = start.year, start.month
    while (y, m) <= (end.year, end.month):
        months.append(f"{y:04d}-{m:02d}")
        if m == 12:
            y += 1
            m = 1
        else:
            m += 1
    return months


def fetch_month_availability(year_month: str, timeout: int = 20) -> list[dict[str, Any]]:
    url = f"{API_BASE}/products/{PRODUCT_ID}/availability/{year_month}"
    req = urllib.request.Request(
        url,
        headers={
            "x-api-key": API_KEY,
            "Accept": "application/json",
            "Accept-Language": "en",
            "User-Agent": "Mozilla/5.0 (compatible; TeideTicketMonitor/1.0)",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        payload = json.loads(resp.read().decode("utf-8"))
    return payload.get("availability", [])


def check_availability(
    start_date: dt.date,
    end_date: dt.date,
    min_tickets: int = 2,
    time_from: str = "08:00",
    time_to: str = "15:00",
) -> dict[str, list[dict[str, Any]]]:
    results: dict[str, list[dict[str, Any]]] = {}

    for ym in iter_months(start_date, end_date):
        days = fetch_month_availability(ym)
        for day in days:
            date_str = day.get("date")
            if not date_str:
                continue
            try:
                d = dt.date.fromisoformat(date_str)
            except ValueError:
                continue
            if not (start_date <= d <= end_date):
                continue

            matching_slots: list[dict[str, Any]] = []
            for s in day.get("sessions", []):
                avail = int(s.get("available", 0))
                if avail < min_tickets:
                    continue
                session_time = str(s.get("session", ""))[:5]
                if time_from and session_time < time_from:
                    continue
                if time_to and session_time > time_to:
                    continue
                matching_slots.append(
                    {
                        "time": session_time,
                        "available": avail,
                        "max_quantity": int(s.get("max_quantity", 0)),
                    }
                )

            if matching_slots:
                matching_slots.sort(key=lambda x: x["time"])
                results[date_str] = matching_slots

    return dict(sorted(results.items()))


def load_state(state_path: Path) -> tuple[dict[str, list[dict[str, Any]]], float]:
    """Return (previous_slots, last_heartbeat_ts). Supports legacy flat state format."""
    if not state_path.exists():
        return {}, 0.0
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and "slots" in raw:
            return raw.get("slots", {}), float(raw.get("last_heartbeat_ts", 0.0))
        if isinstance(raw, dict):
            return raw, 0.0
    except Exception:
        pass
    return {}, 0.0


def save_state(
    state_path: Path,
    slots: dict[str, list[dict[str, Any]]],
    last_heartbeat_ts: float,
) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "slots": slots,
        "last_heartbeat_ts": last_heartbeat_ts,
    }
    state_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")


def find_new_slots(
    current: dict[str, list[dict[str, Any]]],
    prev_slots: dict[str, list[dict[str, Any]]],
) -> dict[str, list[dict[str, Any]]]:
    prev_keys: set[tuple[str, str]] = set()
    for date_str, slots in prev_slots.items():
        for slot in slots:
            prev_keys.add((date_str, slot["time"]))

    new_only: dict[str, list[dict[str, Any]]] = {}
    for date_str, slots in current.items():
        fresh = [s for s in slots if (date_str, s["time"]) not in prev_keys]
        if fresh:
            new_only[date_str] = fresh
    return new_only


def send_telegram(
    bot_token: str,
    chat_id: str,
    text: str,
    silent: bool = False,
) -> None:
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    data = urllib.parse.urlencode(
        {
            "chat_id": chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": "true",
            "disable_notification": "true" if silent else "false",
        }
    ).encode("utf-8")
    req = urllib.request.Request(url, data=data, method="POST")
    with urllib.request.urlopen(req, timeout=20) as resp:
        result = json.loads(resp.read().decode("utf-8"))
        if not result.get("ok"):
            raise RuntimeError(f"Telegram API error: {result}")


def format_alert(
    new_slots: dict[str, list[dict[str, Any]]],
    all_slots: dict[str, list[dict[str, Any]]],
    min_tickets: int,
    start_date: dt.date,
    end_date: dt.date,
    time_from: str,
    time_to: str,
) -> str:
    lines = [
        "🚨🔥🚡 <b>БИЛЕТЫ ПОЯВИЛИСЬ! Volcano Teide</b>",
        f"<i>{PRODUCT_NAME} (мин. {min_tickets} бил. на одно время)</i>",
        "",
    ]
    for date_str, slots in new_slots.items():
        slot_str = ", ".join(f"<b>{s['time']}</b> ({s['available']} шт.)" for s in slots)
        lines.append(f"📅 <b>{date_str}</b>: {slot_str}")

    if all_slots != new_slots:
        lines.extend(["", f"Все доступные слоты ({start_date} – {end_date}, {time_from}–{time_to}):"])
        for date_str, slots in all_slots.items():
            slot_str = ", ".join(f"{s['time']} ({s['available']} шт.)" for s in slots)
            lines.append(f"• {date_str}: {slot_str}")

    lines.extend(["", f"👉 <a href=\"{BOOKING_URL}\">ОТКРЫТЬ БРОНИРОВАНИЕ</a>"])
    return "\n".join(lines)


def format_heartbeat(
    start_date: dt.date,
    end_date: dt.date,
    time_from: str,
    time_to: str,
    total_current: int,
) -> str:
    now_str = dt.datetime.now(dt.timezone.utc).strftime("%H:%M")
    d_range = f"{start_date.strftime('%d.%m')}–{end_date.strftime('%d.%m')}"
    if total_current == 0:
        return f"🩶 {now_str} — проверено, билетов на двоих ({d_range}, {time_from}–{time_to}) пока нет"
    return f"🩶 {now_str} — проверено, активных слотов на двоих: {total_current} (новых нет)"


def main() -> int:
    p = argparse.ArgumentParser(description="Check Volcano Teide tickets and notify via Telegram.")
    p.add_argument("--from", dest="date_from", default=os.environ.get("DATE_FROM", "2026-12-23"))
    p.add_argument("--to", dest="date_to", default=os.environ.get("DATE_TO", "2026-12-28"))
    p.add_argument("--time-from", default=os.environ.get("TIME_FROM", "08:00"))
    p.add_argument("--time-to", default=os.environ.get("TIME_TO", "15:00"))
    p.add_argument("--min-tickets", type=int, default=int(os.environ.get("MIN_TICKETS", "2")))
    p.add_argument("--heartbeat-seconds", type=int, default=int(os.environ.get("HEARTBEAT_SECONDS", "3300")))
    p.add_argument("--state-file", type=Path, default=Path("state.json"))
    p.add_argument("--test", action="store_true", help="Send a test Telegram message with current status")
    args = p.parse_args()

    start_date = dt.date.fromisoformat(args.date_from)
    end_date = dt.date.fromisoformat(args.date_to)

    if not args.test and dt.date.today() > end_date:
        print(f"End date {end_date} has passed; skipping check.")
        return 0

    bot_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()

    try:
        current = check_availability(
            start_date=start_date,
            end_date=end_date,
            min_tickets=args.min_tickets,
            time_from=args.time_from,
            time_to=args.time_to,
        )
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
        print(f"ERROR fetching availability: {e}", file=sys.stderr)
        return 1

    prev_slots, last_heartbeat_ts = load_state(args.state_file)
    new_slots = find_new_slots(current, prev_slots)
    now_ts = dt.datetime.now(dt.timezone.utc).timestamp()

    total_current = sum(len(v) for v in current.values())
    total_new = sum(len(v) for v in new_slots.values())
    print(f"Checked {start_date}..{end_date} ({args.time_from}-{args.time_to}, >= {args.min_tickets}): current={total_current}, new={total_new}")

    if args.test:
        if not bot_token or not chat_id:
            print("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set for --test", file=sys.stderr)
            return 1
        status_line = (
            "Найдены слоты:\n" + "\n".join(
                f"• {d}: " + ", ".join(f"{s['time']} ({s['available']} шт.)" for s in sl)
                for d, sl in current.items()
            )
            if current
            else "Сейчас подходящих слотов на двоих в этом диапазоне нет."
        )
        msg = (
            f"✅ <b>[Тест] GitHub Actions мониторинг Volcano Teide активен</b>\n\n"
            f"• <b>Билет:</b> {PRODUCT_NAME}\n"
            f"• <b>Даты:</b> {start_date} – {end_date}\n"
            f"• <b>Время:</b> {args.time_from} – {args.time_to}\n"
            f"• <b>Билетов на одно время:</b> ≥ {args.min_tickets}\n"
            f"• <b>Интервал:</b> каждые 15 минут (24/7)\n"
            f"• <b>Тик раз в час:</b> 🩶 (бесшумно)\n"
            f"• <b>Наличие билетов:</b> 🚨🔥🚡 (со звуком)\n\n"
            f"{status_line}\n\n"
            f"👉 <a href=\"{BOOKING_URL}\">Страница бронирования</a>"
        )
        send_telegram(bot_token, chat_id, msg, silent=False)
        save_state(args.state_file, current, now_ts)
        print("Test notification sent to Telegram.")
        return 0

    if new_slots:
        if not bot_token or not chat_id:
            print("FOUND NEW SLOTS, but TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID missing!", file=sys.stderr)
            print(json.dumps(new_slots, ensure_ascii=False))
            return 1
        msg = format_alert(
            new_slots=new_slots,
            all_slots=current,
            min_tickets=args.min_tickets,
            start_date=start_date,
            end_date=end_date,
            time_from=args.time_from,
            time_to=args.time_to,
        )
        send_telegram(bot_token, chat_id, msg, silent=False)
        save_state(args.state_file, current, now_ts)
        print("Alert sent to Telegram:", json.dumps(new_slots, ensure_ascii=False))
        return 0

    if args.heartbeat_seconds > 0 and (now_ts - last_heartbeat_ts) >= args.heartbeat_seconds:
        if bot_token and chat_id:
            hb = format_heartbeat(start_date, end_date, args.time_from, args.time_to, total_current)
            send_telegram(bot_token, chat_id, hb, silent=True)
            last_heartbeat_ts = now_ts
            print("Silent hourly heartbeat sent to Telegram.")

    save_state(args.state_file, current, last_heartbeat_ts)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
