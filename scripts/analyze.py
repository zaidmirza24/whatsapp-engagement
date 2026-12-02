"""Steps 5-6: per-post engagement and per-group weekly metrics.

For each of my posts in a group:
  delivered / read / played  -> distinct people whose phones sent that receipt
  sent                       -> group members other than me (the group's CURRENT size, not its size at post time)
  read_rate                  -> read / sent
  reactions                  -> emoji reactions from others
  replies                    -> messages by others after the post, until my next post in that group
                                (capped at reply_window_hours)
  unique_responders, minutes_to_first_reply

Writes to data/out/:
  posts_all.csv, posts_<week>.csv, summary_<week>.md, report_<week>.md, dashboard.json,
  top_members_<week>.csv, top_members_all.csv (per group: top 10 fastest readers and top 10 reactors)
"""
import csv
import hashlib
import json
import math
import statistics
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta

from common import IST, OUT, load_config, parse_db_ts
import build_dataset

POST_FIELDS = ["week", "date", "time", "group", "chat_jid", "message_id", "type", "media_id", "filename", "link",
               "text", "sent", "delivered", "read", "played", "read_rate", "reads_within_1h", "reactions", "top_reactions",
               "replies", "unique_responders", "minutes_to_first_reply", "source", "account", "chat_type"]


def _med(xs):
    xs = [x for x in xs if x is not None and x != ""]
    return round(statistics.median(xs), 1) if xs else None


def _avg(xs):
    xs = [x for x in xs if x is not None and x != ""]
    return round(sum(xs) / len(xs), 1) if xs else None


def analyze(week: str | None = None) -> dict:
    cfg = load_config()
    d = build_dataset.build()
    rows, ident = d["rows"], d["ident"]
    # nothing ticked = all groups (personal chats are only analysed when ticked)
    selected = set(cfg["campaign_groups"]) or {j for j in d["groups"] if j.endswith("@g.us")}
    window = timedelta(hours=float(cfg.get("reply_window_hours") or 24))

    rec = defaultdict(lambda: defaultdict(dict))  # (chat, msg) -> type -> person -> ts
    for r in d["receipts"]:
        person = ident.canon(r["participant_alt"] or r["participant"])
        if ident.is_me(person):
            continue
        rec[(r["chat_jid"], r["message_id"])][r["type"]].setdefault(person, parse_db_ts(r["timestamp"]))
    rx = defaultdict(list)  # (chat, msg) -> [(person, emoji)]
    for r in d["reactions"]:
        if not ident.is_me(r["reactor"]):
            rx[(r["chat_jid"], r["message_id"])].append((ident.canon(r["reactor"]), r["emoji"]))

    people, pidx = [], {}  # members who read/reacted: index -> name + phone (for the Top members lists)

    def person_ix(u):
        if u not in pidx:
            pidx[u] = len(people)
            nm = ident.name(u)
            people.append({"name": "" if nm == u else nm, "phone": ident.phone(u)})
        return pidx[u]

    by_group = defaultdict(list)
    for r in rows:
        if r["chat_jid"] in selected:
            by_group[r["chat_jid"]].append(r)

    posts, activity = [], Counter()
    daily = defaultdict(Counter)  # chat_jid -> date -> all messages in the group that day
    for jid, msgs in by_group.items():
        mine_idx = [i for i, m in enumerate(msgs) if m["is_from_me"]]
        for m in msgs:
            activity[(jid, m["week"])] += 1
            daily[jid][m["date"]] += 1
        for n, i in enumerate(mine_idx):
            p = msgs[i]
            end = p["timestamp"] + window
            if n + 1 < len(mine_idx):
                end = min(end, msgs[mine_idx[n + 1]]["timestamp"])
            replies = [m for m in msgs[i + 1:] if not m["is_from_me"] and p["timestamp"] < m["timestamp"] <= end]
            kinds = rec.get((jid, p["message_id"]), {}) if p["message_id"] else {}
            delivered = set().union(*kinds.values()) if kinds else set()
            read = set(kinds.get("read", {})) | set(kinds.get("played", {}))
            read_ts = [t for k in ("read", "played") for t in kinds.get(k, {}).values() if t]
            reacts = rx.get((jid, p["message_id"]), []) if p["message_id"] else []
            emojis = [e for _, e in reacts]
            has_receipts = p["source"] == "live"
            read_at = {}  # person -> first read/played time
            for k in ("read", "played"):
                for u, t in kinds.get(k, {}).items():
                    if t and (u not in read_at or t < read_at[u]):
                        read_at[u] = t
            # sent to = everyone in the chat but me (group size from the bridge; a one-to-one chat is 1 person)
            sent = (d["group_sizes"].get(jid, 0) - 1) if jid.endswith("@g.us") else 1
            sent = max(sent, len(delivered)) if sent > 0 else 0  # never below who we know received it
            posts.append({
                "week": p["week"], "date": p["date"], "time": p["timestamp"].strftime("%H:%M"),
                "hour": p["hour"], "group": p["group"], "chat_jid": jid, "message_id": p["message_id"],
                "type": p["media_type"] or "text", "media_id": p["media_id"], "filename": p["filename"],
                "link": p["link"], "text": (p["content"] or "").replace("\n", " ")[:140],
                "sent": sent or "",
                "delivered": len(delivered) if has_receipts else "",
                "read": len(read) if has_receipts else "",
                "played": len(kinds.get("played", {})) if has_receipts else "",
                "read_rate": round(len(read) / sent, 2) if has_receipts and sent else "",
                "reads_within_1h": sum(1 for t in read_ts if t - p["timestamp"] <= timedelta(hours=1)) if has_receipts else "",
                "reactions": len(emojis) if has_receipts else "",
                "top_reactions": "".join(e for e, _ in Counter(emojis).most_common(3)),
                "replies": len(replies),
                "unique_responders": len({m["sender_id"] for m in replies}),
                "minutes_to_first_reply": round((replies[0]["timestamp"] - p["timestamp"]).total_seconds() / 60, 1) if replies else "",
                "source": p["source"],
                "account": p.get("account", ""),
                "chat_type": "group" if jid.endswith("@g.us") else "personal",
                "weekday": p["timestamp"].weekday(),  # 0 = Monday
                "month": p["timestamp"].strftime("%Y-%m"),
                # anonymous codes (not phone numbers) so the dashboard can count unique repliers over any range
                "responders": sorted({hashlib.sha1(m["sender_id"].encode()).hexdigest()[:10] for m in replies}),
                # [person index, minutes from post to read], fastest first; [person index, emoji]
                "readers": [[person_ix(u), max(0.0, round((t - p["timestamp"]).total_seconds() / 60, 1))]
                            for u, t in sorted(read_at.items(), key=lambda x: x[1])] if has_receipts else [],
                "reactors": [[person_ix(u), e] for u, e in reacts] if has_receipts else [],
                "_ts": p["timestamp"],
            })
    posts.sort(key=lambda p: p["_ts"], reverse=True)

    weeks = sorted({p["week"] for p in posts}, reverse=True)
    if week is None:
        week = weeks[0] if weeks else datetime.now(IST).strftime("%G-W%V")

    weekly = []
    for (jid, wk), group_posts in _group(posts, lambda p: (p["chat_jid"], p["week"])).items():
        weekly.append({
            "week": wk, "group": group_posts[0]["group"], "chat_jid": jid, "posts": len(group_posts),
            "group_messages": activity[(jid, wk)],
            "avg_delivered": _avg([p["delivered"] for p in group_posts]),
            "avg_read": _avg([p["read"] for p in group_posts]),
            "avg_read_rate": _avg([p["read_rate"] for p in group_posts]),
            "reactions": sum(p["reactions"] or 0 for p in group_posts),
            "replies": sum(p["replies"] for p in group_posts),
            "unique_responders": _unique_week(by_group[jid], group_posts, window),
            "reply_rate": round(sum(1 for p in group_posts if p["replies"]) / len(group_posts), 2),
            "median_min_to_first_reply": _med([p["minutes_to_first_reply"] for p in group_posts]),
            "posting_hours": " ".join(f"{h:02d}h" for h in sorted({p["hour"] for p in group_posts})),
        })
    weekly.sort(key=lambda w: (w["week"], w["posts"]), reverse=True)

    hours = []
    for h, hp in sorted(_group(posts, lambda p: p["hour"]).items()):
        hours.append({"hour": h, "posts": len(hp), "avg_read": _avg([p["read"] for p in hp]),
                      "avg_replies": _avg([p["replies"] for p in hp]),
                      "avg_reactions": _avg([p["reactions"] for p in hp])})

    _write_outputs(posts, weekly, hours, week)
    _write_top_members(OUT / f"top_members_{week}.csv", [p for p in posts if p["week"] == week], people)
    _write_top_members(OUT / "top_members_all.csv", posts, people)
    dash = {
        "generated": datetime.now(IST).strftime("%Y-%m-%d %H:%M"), "week": week, "weeks": weeks,
        "posts": [{k: v for k, v in p.items() if k != "_ts"} for p in posts],
        "weekly": weekly, "hours": hours,
        "activity": {jid: dict(c) for jid, c in daily.items()},
        "group_names": {jid: d["groups"].get(jid, jid) for jid in by_group},
        "accounts": ident.my_accounts,  # my linked phone numbers -> profile names
        "people": people,  # index used by posts[].readers / posts[].reactors
        "groups_selected": len(selected), "messages": len(rows),
        "export_rows_added": d["export_rows_added"],
    }
    (OUT / "dashboard.json").write_text(json.dumps(dash, ensure_ascii=False), encoding="utf-8")
    return dash


def _unique_week(msgs, group_posts, window):
    """Distinct people who replied to any of these posts."""
    people = set()
    for p in group_posts:
        start, end = p["_ts"], p["_ts"] + window
        later_mine = [m["timestamp"] for m in msgs if m["is_from_me"] and m["timestamp"] > start]
        if later_mine:
            end = min(end, later_mine[0])
        people |= {m["sender_id"] for m in msgs if not m["is_from_me"] and start < m["timestamp"] <= end}
    return len(people)


TOP_FIELDS = ["group", "list", "rank", "name", "phone", "posts_read", "median_min_to_read", "times_in_first_3",
              "posts_reacted", "react_rate", "top_emojis", "my_posts_with_receipts"]


def top_members(posts, n=10):
    """Per group: fastest readers and most frequent reactors among my live posts (receipts only exist for those).

    Fastest = lowest median minutes from my post to their read; only people who read at least 3 and at least 20%
    of the posts (or all of them, when there are fewer than 3), so a few lucky reads don't top the list.
    """
    out = {}
    for jid, gp in _group(posts, lambda p: p["chat_jid"]).items():
        live = [p for p in gp if p["source"] == "live"]
        if not live:
            continue
        mins, first3, reacts = defaultdict(list), Counter(), defaultdict(Counter)
        for p in live:
            for i, (ix, m) in enumerate(p["readers"]):
                mins[ix].append(m)
                first3[ix] += i < 3
            for ix, e in p["reactors"]:
                reacts[ix][e] += 1
        need = min(len(live), max(3, math.ceil(len(live) * 0.2)))
        readers = sorted(((ix, statistics.median(ms), len(ms)) for ix, ms in mins.items() if len(ms) >= need),
                         key=lambda x: (x[1], -x[2]))[:n]
        reactors = sorted(reacts.items(), key=lambda x: -sum(x[1].values()))[:n]
        out[jid] = {"group": gp[0]["group"], "live": len(live), "first3": first3,
                    "readers": readers, "reactors": reactors}
    return out


def _write_top_members(path, posts, people):
    rows = []
    for t in top_members(posts).values():
        for rank, (ix, med, cnt) in enumerate(t["readers"], 1):
            rows.append({"group": t["group"], "list": "fastest_readers", "rank": rank, **people[ix],
                         "posts_read": cnt, "median_min_to_read": round(med, 1), "times_in_first_3": t["first3"][ix],
                         "my_posts_with_receipts": t["live"]})
        for rank, (ix, em) in enumerate(t["reactors"], 1):
            k = sum(em.values())
            rows.append({"group": t["group"], "list": "top_reactors", "rank": rank, **people[ix],
                         "posts_reacted": k, "react_rate": round(k / t["live"], 2),
                         "top_emojis": "".join(e for e, _ in em.most_common(3)), "my_posts_with_receipts": t["live"]})
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=TOP_FIELDS)
        w.writeheader()
        w.writerows(rows)


def _group(items, keyf):
    out = defaultdict(list)
    for it in items:
        out[keyf(it)].append(it)
    return out


def _write_outputs(posts, weekly, hours, week):
    def write_csv(path, data):
        with open(path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.DictWriter(f, fieldnames=POST_FIELDS, extrasaction="ignore")
            w.writeheader()
            w.writerows(data)

    write_csv(OUT / "posts_all.csv", posts)
    wk_posts = [p for p in posts if p["week"] == week]
    write_csv(OUT / f"posts_{week}.csv", wk_posts)
    wk = [w for w in weekly if w["week"] == week]

    cols = ["group", "posts", "avg_delivered", "avg_read", "avg_read_rate", "reactions", "replies",
            "unique_responders", "reply_rate", "median_min_to_first_reply", "group_messages"]
    table = ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
    for w in wk:
        table.append("| " + " | ".join("" if w[c] is None else str(w[c]) for c in cols) + " |")

    summary = [f"# Summary {week}", ""]
    for w in wk:
        summary.append(
            f"- **{w['group']}**: {w['posts']} posts at {w['posting_hours']}; avg read by {w['avg_read'] or 0}"
            f" of {w['avg_delivered'] or 0} delivered; {w['replies']} replies from {w['unique_responders']} people;"
            f" {w['reactions']} reactions; first reply after {w['median_min_to_first_reply'] or '-'} min (median).")
    summary += ["", "## All groups", ""] + table
    (OUT / f"summary_{week}.md").write_text("\n".join(summary) + "\n", encoding="utf-8")

    ranked = sorted(wk, key=lambda w: (w["avg_read"] or 0) + 3 * (w["replies"] / max(w["posts"], 1)), reverse=True)
    best_hours = sorted([h for h in hours if h["posts"] >= 2], key=lambda h: h["avg_read"] or 0, reverse=True)[:3]
    top_posts = sorted(wk_posts, key=lambda p: (p["read"] or 0, p["replies"]), reverse=True)[:5]
    report = [
        f"# WhatsApp campaign report: {week}", "",
        f"{len(wk_posts)} posts across {len(wk)} groups.", "",
        "## Groups ranked by engagement", "",
        *[f"{i}. {w['group']}: avg {w['avg_read'] or 0} reads/post, {w['replies']} replies, {w['reactions']} reactions"
          for i, w in enumerate(ranked, 1)],
        "", "## Best posting hours (all time, by average reads)", "",
        *[f"- {h['hour']:02d}:00 IST: {h['avg_read']} reads, {h['avg_replies']} replies per post ({h['posts']} posts)"
          for h in best_hours],
        "", "## Top posts this week", "",
        *[f"- {p['date']} {p['time']} in {p['group']} ({p['type']}): {p['read'] or 0} reads, {p['replies']} replies"
          f" | {p['text'][:80] or p['filename'] or p['media_id']}" for p in top_posts],
        "", "## Notes", "",
        "- Read counts only include members who have read receipts switched on.",
        "- Read rate = read / sent, where sent is the group's current member count minus me.",
        "- Posts imported from chat exports have replies but no read/delivered/reaction data.",
        "", "## Table", "", *table,
    ]
    (OUT / f"report_{week}.md").write_text("\n".join(report) + "\n", encoding="utf-8")


if __name__ == "__main__":
    dash = analyze(sys.argv[1] if len(sys.argv) > 1 else None)
    print(f"{len(dash['posts'])} posts analysed, week {dash['week']}; files in {OUT}")
