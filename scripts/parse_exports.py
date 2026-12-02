"""Step 2: parse WhatsApp "Export chat" .txt files.

Handles Android ("31/12/23, 9:15 pm - Name: text") and iOS ("[31/12/23, 9:15:30 PM] Name: text"),
12h/24h clocks, day-first or month-first dates, multi-line messages and system lines.

Exports are saved by the UI as data/exports/<chat_jid>.txt so the group is known from the file name.
"""
import re
import sys
from datetime import datetime
from pathlib import Path

from common import EXPORTS, IST

# date, time, rest
ANDROID = re.compile(r"^(\d{1,2}[/.\-]\d{1,2}[/.\-]\d{2,4}),?\s+(\d{1,2}[:.]\d{2}(?:[:.]\d{2})?\s*(?:[aApP]\.?\s?[mM]\.?)?)\s+-\s+(.*)$")
IOS = re.compile(r"^\[(\d{1,2}[/.\-]\d{1,2}[/.\-]\d{2,4}),?\s+(\d{1,2}[:.]\d{2}(?:[:.]\d{2})?\s*(?:[aApP]\.?\s?[mM]\.?)?)\]\s+(.*)$")
INVISIBLE = dict.fromkeys(map(ord, "‎‏‪‫‬‭‮﻿"), None)
MEDIA_MARKERS = ("<media omitted>", "image omitted", "video omitted", "audio omitted", "sticker omitted",
                 "document omitted", "gif omitted", "<attached:")


def _clean(line: str) -> str:
    return line.translate(INVISIBLE).replace(" ", " ").replace(" ", " ").rstrip("\r\n")


def _date_order(dates: list[str]) -> str:
    """'dmy' or 'mdy', decided from the whole file."""
    for d in dates:
        a, b = (int(x) for x in re.split(r"[/.\-]", d)[:2])
        if a > 12:
            return "dmy"
        if b > 12:
            return "mdy"
    return "dmy"  # India default


def _parse_dt(d: str, t: str, order: str) -> datetime | None:
    p = [int(x) for x in re.split(r"[/.\-]", d)]
    day, month = (p[0], p[1]) if order == "dmy" else (p[1], p[0])
    year = p[2] + 2000 if p[2] < 100 else p[2]
    t = t.strip().lower().replace(".", ":").replace(" ", "")
    ampm = None
    for suf in ("am", "pm", "a:m:", "p:m:", "a:m", "p:m"):
        if t.endswith(suf):
            ampm = "pm" if suf.startswith("p") else "am"
            t = t[: -len(suf)].rstrip(":")
            break
    hms = [int(x) for x in t.split(":") if x]
    h, m, s = (hms + [0, 0])[:3]
    if ampm == "pm" and h < 12:
        h += 12
    if ampm == "am" and h == 12:
        h = 0
    try:
        return datetime(year, month, day, h, m, s, tzinfo=IST)
    except ValueError:
        return None


def parse_text(text: str, chat_jid: str, my_name: str) -> list[dict]:
    lines = [_clean(l) for l in text.splitlines()]
    heads = []
    for l in lines:
        m = IOS.match(l) or ANDROID.match(l)
        heads.append(m)
    order = _date_order([m.group(1) for m in heads if m][:500])
    me = my_name.strip().casefold()

    rows, cur = [], None
    for line, m in zip(lines, heads):
        if m:
            if cur:
                rows.append(cur)
            ts = _parse_dt(m.group(1), m.group(2), order)
            rest = m.group(3)
            if ": " in rest and ts:
                sender, content = rest.split(": ", 1)
                cur = {"chat_jid": chat_jid, "sender": sender.strip(), "timestamp": ts, "content": content,
                       "is_from_me": bool(me) and sender.strip().casefold() == me, "source": "export"}
            else:
                cur = None  # system line: joined, left, changed subject, encryption notice ...
        elif cur is not None:
            cur["content"] += "\n" + line
    if cur:
        rows.append(cur)

    for r in rows:
        low = r["content"].strip().casefold()
        r["media_type"] = "media" if any(low.startswith(x) or x in low[:40] for x in MEDIA_MARKERS) else ""
        if r["media_type"]:
            r["content"] = ""
    return rows


def load_all(my_name: str) -> list[dict]:
    rows = []
    for f in sorted(EXPORTS.glob("*.txt")):
        chat_jid = f.stem  # saved by the UI as <chat_jid>.txt
        rows += parse_text(f.read_text(encoding="utf-8", errors="replace"), chat_jid, my_name)
    return rows


if __name__ == "__main__":
    # Usage: python scripts/parse_exports.py <file.txt> [my name]
    f = Path(sys.argv[1])
    out = parse_text(f.read_text(encoding="utf-8", errors="replace"), f.stem, sys.argv[2] if len(sys.argv) > 2 else "")
    print(f"{len(out)} messages, {sum(r['is_from_me'] for r in out)} mine, {sum(bool(r['media_type']) for r in out)} media")
    if out:
        print("first:", out[0]["timestamp"], "| last:", out[-1]["timestamp"])
