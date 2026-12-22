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


def _to_minutes(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def check_availability(
    start_date: dt.date,
    end_date: dt.date,
    min_tickets: int = 2,
    time_from: str = "08:00",
    time_to: str = "15:00",
    max_spread_minutes: int = 30,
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

            exact_slots: list[dict[str, Any]] = []
            single_slots: list[dict[str, Any]] = []

            for s in day.get("sessions", []):
                avail = int(s.get("available", 0))
                if avail <= 0:
                    continue
                session_time = str(s.get("session", ""))[:5]
                if time_from and session_time < time_from:
                    continue
                if time_to and session_time > time_to:
                    continue
                if avail >= min_tickets:
                    exact_slots.append(
                        {
                            "time": session_time,
                            "available": avail,
                            "max_quantity": int(s.get("max_quantity", 0)),
                            "kind": "exact",
                        }
                    )
                elif min_tickets == 2 and max_spread_minutes > 0 and avail == 1:
                    single_slots.append(
                        {
                            "time": session_time,
                            "available": avail,
                            "max_quantity": int(s.get("max_quantity", 0)),
                        }
                    )

            exact_slots.sort(key=lambda x: x["time"])
            single_slots.sort(key=lambda x: x["time"])

            split_pairs: list[dict[str, Any]] = []
            for i in range(len(single_slots)):
                t1 = _to_minutes(single_slots[i]["time"])
                for j in range(i + 1, len(single_slots)):
                    t2 = _to_minutes(single_slots[j]["time"])
                    diff = t2 - t1
                    if diff <= max_spread_minutes:
                        split_pairs.append(
                            {
                                "time": f"{single_slots[i]['time']}+{single_slots[j]['time']}",
                                "available": 2,
                                "spread_minutes": diff,
                                "kind": "split",
                            }
                        )
                    else:
                        break

            combined = exact_slots + split_pairs
            if combined:
                results[date_str] = combined

    return dict(sorted(results.items()))


def load_state(state_path: Path) -> tuple[dict[str, list[dict[str, Any]]], float, list[str], int]:
    """Return (previous_slots, last_heartbeat_ts, subscribers, last_update_id)."""
    if not state_path.exists():
        return {}, 0.0, [], 0
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and "slots" in raw:
            subs = [str(c) for c in raw.get("subscribers", []) if str(c).strip()]
            return (
                raw.get("slots", {}),
                float(raw.get("last_heartbeat_ts", 0.0)),
                sorted(set(subs)),
                int(raw.get("last_update_id", 0)),
            )
        if isinstance(raw, dict):
            return raw, 0.0, [], 0
    except Exception:
        pass
    return {}, 0.0, [], 0


def save_state(
    state_path: Path,
    slots: dict[str, list[dict[str, Any]]],
    last_heartbeat_ts: float,
    subscribers: list[str],
    last_update_id: int,
) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "slots": slots,
        "last_heartbeat_ts": last_heartbeat_ts,
        "subscribers": sorted(set(str(c) for c in subscribers if str(c).strip())),
        "last_update_id": last_update_id,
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
) -> bool:
    """Send a Telegram message. Returns False if the user blocked the bot (403)."""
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
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            result = json.loads(resp.read().decode("utf-8"))
            if not result.get("ok"):
                raise RuntimeError(f"Telegram API error: {result}")
        return True
    except urllib.error.HTTPError as e:
        if e.code == 403:
            print(f"Subscriber {chat_id} blocked the bot (HTTP 403); removing.", file=sys.stderr)
            return False
        raise


def sync_subscribers(
    bot_token: str,
    persisted_subs: list[str],
    last_update_id: int,
    seed_chat_ids: list[str],
    start_date: dt.date,
    end_date: dt.date,
    time_from: str,
    time_to: str,
    min_tickets: int,
) -> tuple[list[str], int]:
    """Fetch new Telegram updates to add/remove subscribers and welcome newly joined users."""
    known_before = set(persisted_subs) | set(seed_chat_ids)
    subs = set(known_before)
    max_update_id = last_update_id

    if not bot_token:
        return sorted(subs), max_update_id

    params = {"timeout": "0"}
    if last_update_id > 0:
        params["offset"] = str(last_update_id + 1)
    url = f"https://api.telegram.org/bot{bot_token}/getUpdates?{urllib.parse.urlencode(params)}"

    try:
        with urllib.request.urlopen(url, timeout=15) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except Exception as e:
        print(f"WARNING: getUpdates failed ({e}); using existing subscribers.", file=sys.stderr)
        return sorted(subs), max_update_id

    newly_joined: set[str] = set()
    unsubscribed: set[str] = set()

    for item in payload.get("result", []):
        uid = int(item.get("update_id", 0))
        if uid > max_update_id:
            max_update_id = uid

        if "my_chat_member" in item:
            mcm = item["my_chat_member"]
            cid = str(mcm.get("chat", {}).get("id", ""))
            status = mcm.get("new_chat_member", {}).get("status", "")
            if cid and status in ("kicked", "left"):
                subs.discard(cid)
                newly_joined.discard(cid)
            continue

        msg = item.get("message") or item.get("edited_message")
        if not msg or "chat" not in msg:
            continue
        cid = str(msg["chat"]["id"])
        text = str(msg.get("text", "")).strip().lower()

        if text.startswith("/stop") or text.startswith("/unsubscribe"):
            subs.discard(cid)
            newly_joined.discard(cid)
            unsubscribed.add(cid)
        else:
            if cid not in subs:
                newly_joined.add(cid)
            subs.add(cid)
            unsubscribed.discard(cid)

    d_range = f"{start_date.strftime('%d.%m')}–{end_date.strftime('%d.%m')}"
    for cid in sorted(newly_joined):
        welcome = (
            f"✅ <b>Вы подписаны на мониторинг билетов Volcano Teide!</b>\n\n"
            f"• <b>Билет:</b> {PRODUCT_NAME}\n"
            f"• <b>Даты:</b> {d_range}, <b>время:</b> {time_from}–{time_to}\n"
            f"• <b>Минимум билетов на одно время:</b> ≥ {min_tickets}\n"
            f"• 🩶 Раз в час — тихий тик, что проверка работает\n"
            f"• 🚨🔥🚡 Сразу со звуком — как только появятся билеты\n\n"
            f"Чтобы отписаться, отправьте /stop"
        )
        try:
            if not send_telegram(bot_token, cid, welcome, silent=False):
                subs.discard(cid)
        except Exception as e:
            print(f"WARNING: failed to send welcome to {cid}: {e}", file=sys.stderr)

    for cid in sorted(unsubscribed):
        try:
            send_telegram(
                bot_token,
                cid,
                "🔕 Вы отписаны от уведомлений Volcano Teide. Чтобы подписаться снова, отправьте /start.",
                silent=True,
            )
        except Exception as e:
            print(f"WARNING: failed to send unsubscribe ack to {cid}: {e}", file=sys.stderr)

    return sorted(subs), max_update_id


def broadcast_telegram(
    bot_token: str,
    subscribers: list[str],
    text: str,
    silent: bool = False,
) -> list[str]:
    """Send message to all subscribers; returns updated active subscriber list."""
    active: list[str] = []
    for cid in subscribers:
        try:
            ok = send_telegram(bot_token, cid, text, silent=silent)
            if ok:
                active.append(cid)
        except Exception as e:
            print(f"ERROR sending Telegram message to {cid}: {e}", file=sys.stderr)
            active.append(cid)  # keep subscriber on transient errors
    return active


def format_slot(s: dict[str, Any], bold: bool = True) -> str:
    is_split = s.get("kind") == "split" or "+" in str(s.get("time", ""))
    if is_split:
        t1, t2 = str(s["time"]).split("+", 1)
        spread = s.get("spread_minutes")
        spread_txt = f", разброс {spread} мин" if spread is not None else ""
        label = f"<b>{t1} + {t2}</b>" if bold else f"{t1} + {t2}"
        return f"⏱ {label} (по 1 шт.{spread_txt})"
    label = f"<b>{s['time']}</b>" if bold else s["time"]
    return f"🎯 {label} ({s['available']} шт.)"


def format_alert(
    new_slots: dict[str, list[dict[str, Any]]],
    all_slots: dict[str, list[dict[str, Any]]],
    min_tickets: int,
    max_spread_minutes: int,
    start_date: dt.date,
    end_date: dt.date,
    time_from: str,
    time_to: str,
) -> str:
    rule_note = (
        f"≥{min_tickets} бил. на одно время или по 1 в пределах {max_spread_minutes} мин"
        if min_tickets == 2 and max_spread_minutes > 0
        else f"мин. {min_tickets} бил. на одно время"
    )
    lines = [
        "🚨🔥🚡 <b>БИЛЕТЫ ПОЯВИЛИСЬ! Volcano Teide</b>",
        f"<i>{PRODUCT_NAME} ({rule_note})</i>",
        "",
    ]
    for date_str, slots in new_slots.items():
        slot_str = "; ".join(format_slot(s, bold=True) for s in slots)
        lines.append(f"📅 <b>{date_str}</b>: {slot_str}")

    if all_slots != new_slots:
        lines.extend(["", f"Все доступные варианты ({start_date} – {end_date}, {time_from}–{time_to}):"])
        for date_str, slots in all_slots.items():
            slot_str = "; ".join(format_slot(s, bold=False) for s in slots)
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
        return f"🩶 {now_str} — проверено, билетов на двоих ({d_range}, {time_from}–{time_to}, до 30 мин разброса) пока нет"
    return f"🩶 {now_str} — проверено, активных вариантов на двоих: {total_current} (новых нет)"


def main() -> int:
    p = argparse.ArgumentParser(description="Check Volcano Teide tickets and notify via Telegram.")
    p.add_argument("--from", dest="date_from", default=os.environ.get("DATE_FROM", "2026-12-23"))
    p.add_argument("--to", dest="date_to", default=os.environ.get("DATE_TO", "2026-12-28"))
    p.add_argument("--time-from", default=os.environ.get("TIME_FROM", "08:00"))
    p.add_argument("--time-to", default=os.environ.get("TIME_TO", "15:00"))
    p.add_argument("--min-tickets", type=int, default=int(os.environ.get("MIN_TICKETS", "2")))
    p.add_argument("--max-spread-minutes", type=int, default=int(os.environ.get("MAX_SPREAD_MINUTES", "30")))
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
    raw_chat_ids = os.environ.get("TELEGRAM_CHAT_ID", "")
    seed_chat_ids = [c.strip() for c in raw_chat_ids.split(",") if c.strip()]

    prev_slots, last_heartbeat_ts, persisted_subs, last_update_id = load_state(args.state_file)
    subscribers, last_update_id = sync_subscribers(
        bot_token=bot_token,
        persisted_subs=persisted_subs,
        last_update_id=last_update_id,
        seed_chat_ids=seed_chat_ids,
        start_date=start_date,
        end_date=end_date,
        time_from=args.time_from,
        time_to=args.time_to,
        min_tickets=args.min_tickets,
    )
    print(f"Active subscribers ({len(subscribers)}): {subscribers}")

    try:
        current = check_availability(
            start_date=start_date,
            end_date=end_date,
            min_tickets=args.min_tickets,
            time_from=args.time_from,
            time_to=args.time_to,
            max_spread_minutes=args.max_spread_minutes,
        )
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as e:
        print(f"ERROR fetching availability: {e}", file=sys.stderr)
        save_state(args.state_file, prev_slots, last_heartbeat_ts, subscribers, last_update_id)
        return 1

    new_slots = find_new_slots(current, prev_slots)
    now_ts = dt.datetime.now(dt.timezone.utc).timestamp()

    total_current = sum(len(v) for v in current.values())
    total_new = sum(len(v) for v in new_slots.values())
    print(
        f"Checked {start_date}..{end_date} ({args.time_from}-{args.time_to}, "
        f">={args.min_tickets} or spread<={args.max_spread_minutes}m): current={total_current}, new={total_new}"
    )

    if args.test:
        if not bot_token or not subscribers:
            print("TELEGRAM_BOT_TOKEN and at least one subscriber must be present for --test", file=sys.stderr)
            return 1
        status_line = (
            "Найдены варианты:\n" + "\n".join(
                f"• {d}: " + "; ".join(format_slot(s, bold=False) for s in sl)
                for d, sl in current.items()
            )
            if current
            else "Сейчас подходящих вариантов на двоих в этом диапазоне нет."
        )
        msg = (
            f"✅ <b>[Тест] GitHub Actions мониторинг Volcano Teide активен</b>\n\n"
            f"• <b>Билет:</b> {PRODUCT_NAME}\n"
            f"• <b>Даты:</b> {start_date} – {end_date}\n"
            f"• <b>Время:</b> {args.time_from} – {args.time_to}\n"
            f"• <b>Условие:</b> ≥ {args.min_tickets} бил. на одно время <b>или</b> по 1 билету с разбросом ≤ {args.max_spread_minutes} мин\n"
            f"• <b>Подписчиков бота:</b> {len(subscribers)}\n"
            f"• <b>Тик раз в час:</b> 🩶 (бесшумно)\n"
            f"• <b>Наличие билетов:</b> 🚨🔥🚡 (со звуком)\n\n"
            f"{status_line}\n\n"
            f"👉 <a href=\"{BOOKING_URL}\">Страница бронирования</a>"
        )
        subscribers = broadcast_telegram(bot_token, subscribers, msg, silent=False)
        save_state(args.state_file, current, now_ts, subscribers, last_update_id)
        print(f"Test notification sent to {len(subscribers)} subscriber(s).")
        return 0

    if new_slots:
        if not bot_token or not subscribers:
            print("FOUND NEW SLOTS, but TELEGRAM_BOT_TOKEN / subscribers missing!", file=sys.stderr)
            print(json.dumps(new_slots, ensure_ascii=False))
            return 1
        msg = format_alert(
            new_slots=new_slots,
            all_slots=current,
            min_tickets=args.min_tickets,
            max_spread_minutes=args.max_spread_minutes,
            start_date=start_date,
            end_date=end_date,
            time_from=args.time_from,
            time_to=args.time_to,
        )
        subscribers = broadcast_telegram(bot_token, subscribers, msg, silent=False)
        save_state(args.state_file, current, now_ts, subscribers, last_update_id)
        print(f"Alert sent to {len(subscribers)} subscriber(s):", json.dumps(new_slots, ensure_ascii=False))
        return 0

    if args.heartbeat_seconds > 0 and (now_ts - last_heartbeat_ts) >= args.heartbeat_seconds:
        if bot_token and subscribers:
            hb = format_heartbeat(start_date, end_date, args.time_from, args.time_to, total_current)
            subscribers = broadcast_telegram(bot_token, subscribers, hb, silent=True)
            last_heartbeat_ts = now_ts
            print(f"Silent hourly heartbeat sent to {len(subscribers)} subscriber(s).")

    save_state(args.state_file, current, last_heartbeat_ts, subscribers, last_update_id)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
