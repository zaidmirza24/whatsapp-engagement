"""Steps 3-4: merge bridge database + chat exports into one clean dataset.

- groups and one-to-one chats (reports default to groups; personal chats only when ticked)
- sender normalized: LID -> phone number, display name from contacts
- my posts flagged from is_from_me OR sender == my own number/LID (fixes history-sync mislabels)
- exports deduped against the database (same group + minute + text)
- times in Asia/Kolkata; URLs extracted into `link`; media fingerprint in `media_id`

Writes data/out/messages_clean.csv. Opens the bridge databases read-only.
"""
import csv
import re

from common import OUT, Identity, accounts, ensure_dirs, load_config, open_ro, parse_db_ts
import parse_exports

URL_RE = re.compile(r"(https?://[^\s<>\"')\]]+|www\.[^\s<>\"')\]]+)", re.I)
FIELDS = ["chat_jid", "group", "message_id", "timestamp", "date", "week", "hour", "sender_id", "sender_name",
          "is_from_me", "account", "content", "media_type", "media_id", "filename", "link", "source"]


def _key(chat_jid, ts, content):
    return (chat_jid, ts.strftime("%Y-%m-%d %H:%M"), re.sub(r"\s+", " ", (content or "")).strip()[:200].casefold())


def chat_name(jid, stored_name, ident):
    """Group subject for groups; for one-to-one chats the person's name per the privacy setting."""
    if jid.endswith("@g.us"):
        return stored_name or jid
    user = jid.split("@")[0]
    n = ident.name(user)
    return n if n != ident.canon(user) else "+" + ident.canon(user)


def build() -> dict:
    ensure_dirs()
    cfg = load_config()
    ident = Identity(bool(cfg.get("use_contact_names")))
    groups, rows = {}, []
    receipts, reactions = {}, {}
    group_sizes = {}  # chat_jid -> current participant count (me included), as stored by the bridge
    seen_ids = set()

    # every linked account has its own database; a group both accounts are in appears in both -> dedupe by message id
    for acc in accounts():
        if not acc.messages_db.exists():
            continue
        acc_phone = acc.me(remembered=True).get("phone", "")
        con = open_ro(acc.messages_db)
        try:
            has_members = any(c["name"] == "members" for c in con.execute("PRAGMA table_info(chats)"))
            for r in con.execute(f"SELECT jid, name, {'members' if has_members else 'NULL AS members'} FROM chats"):
                if r["jid"] not in groups or groups[r["jid"]] == r["jid"]:
                    groups[r["jid"]] = chat_name(r["jid"], r["name"], ident)
                if r["members"]:
                    group_sizes[r["jid"]] = r["members"]
            for r in con.execute(
                """SELECT id, chat_jid, sender, content, timestamp, is_from_me, media_type, filename, file_sha256
                   FROM messages"""
            ):
                if (r["chat_jid"], r["id"]) in seen_ids:
                    continue
                seen_ids.add((r["chat_jid"], r["id"]))
                ts = parse_db_ts(r["timestamp"])
                if ts is None:
                    continue
                # mine = sent by any of my linked accounts (is_from_me alone could be a previously linked account)
                mine = ident.is_me(r["sender"]) or (
                    bool(r["is_from_me"]) and (not ident.me or not r["sender"]))
                rows.append({
                    "chat_jid": r["chat_jid"], "message_id": r["id"], "timestamp": ts,
                    "sender_id": "me" if mine else ident.canon(r["sender"]),
                    "sender_name": "me" if mine else ident.name(r["sender"]),
                    "is_from_me": mine, "content": r["content"] or "", "media_type": r["media_type"] or "",
                    "media_id": (r["file_sha256"] or b"").hex()[:16],
                    "filename": r["filename"] if r["media_type"] == "document" else "",
                    "source": "live",
                    "account": (ident.canon(r["sender"]) if r["sender"] else acc_phone) if mine else "",
                })
            for r in con.execute(
                    "SELECT chat_jid, message_id, participant, participant_alt, type, timestamp FROM receipts"):
                receipts.setdefault((r["chat_jid"], r["message_id"], r["participant"], r["type"]), dict(r))
            for r in con.execute(
                    "SELECT chat_jid, message_id, reactor, emoji, timestamp FROM reactions WHERE emoji != ''"):
                reactions.setdefault((r["chat_jid"], r["message_id"], r["reactor"]), dict(r))
        finally:
            con.close()
    receipts, reactions = list(receipts.values()), list(reactions.values())

    seen = {_key(r["chat_jid"], r["timestamp"], r["content"]) for r in rows}
    exported = parse_exports.load_all(cfg["my_export_name"])
    added = 0
    for e in exported:
        if _key(e["chat_jid"], e["timestamp"], e["content"]) in seen:
            continue
        seen.add(_key(e["chat_jid"], e["timestamp"], e["content"]))
        name = e["sender"]
        rows.append({
            "chat_jid": e["chat_jid"], "message_id": "", "timestamp": e["timestamp"],
            "sender_id": "me" if e["is_from_me"] else "name:" + name.casefold(),
            "sender_name": "me" if e["is_from_me"] else name,
            "is_from_me": e["is_from_me"], "content": e["content"], "media_type": e["media_type"],
            "media_id": "", "filename": "", "source": "export", "account": "",
        })
        added += 1

    rows.sort(key=lambda r: (r["chat_jid"], r["timestamp"]))
    for r in rows:
        ts = r["timestamp"]
        r["group"] = groups.get(r["chat_jid"], r["chat_jid"])
        r["date"] = ts.strftime("%Y-%m-%d")
        y, w, _ = ts.isocalendar()
        r["week"] = f"{y}-W{w:02d}"
        r["hour"] = ts.hour
        links = URL_RE.findall(r["content"]) if r["is_from_me"] else []
        r["link"] = " ".join(dict.fromkeys(links))

    with open(OUT / "messages_clean.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        for r in rows:
            w.writerow({**r, "timestamp": r["timestamp"].strftime("%Y-%m-%d %H:%M:%S")})

    return {"rows": rows, "groups": groups, "group_sizes": group_sizes, "receipts": receipts, "reactions": reactions,
            "ident": ident, "export_rows_added": added, "export_rows_total": len(exported)}


if __name__ == "__main__":
    d = build()
    print(f"messages_clean.csv: {len(d['rows'])} rows "
          f"({d['export_rows_added']} from exports, {d['export_rows_total'] - d['export_rows_added']} export duplicates skipped)")
