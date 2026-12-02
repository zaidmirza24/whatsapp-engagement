"""Step 1: read-only inspection of the whatsapp-bridge messages.db.

Prints the real schema, row counts, and per-group date ranges.
Prints no message text. Opens the database with mode=ro, so it cannot write.

Usage: python scripts/inspect_db.py [path/to/messages.db]
"""
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

DEFAULT_DB = Path(__file__).resolve().parent.parent / "whatsapp-mcp" / "whatsapp-bridge" / "store" / "messages.db"

EXPECTED = {
    "chats": {"jid", "name", "last_message_time"},
    "messages": {"id", "chat_jid", "sender", "content", "timestamp", "is_from_me", "media_type"},
}


def open_ro(path: Path) -> sqlite3.Connection:
    uri = f"file:{path.as_posix()}?mode=ro"
    return sqlite3.connect(uri, uri=True)


def fmt_ts(value) -> str:
    """Bridge stores timestamps as text (Go time) — show as-is, but also try to parse."""
    if value is None:
        return "-"
    s = str(value)
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).strftime("%Y-%m-%d %H:%M %z")
    except ValueError:
        return s


def main() -> int:
    db = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_DB
    if not db.exists():
        print(f"Database not found: {db}")
        print("Start the bridge (go run main.go in whatsapp-bridge/) and scan the QR code first.")
        return 1

    con = open_ro(db)
    cur = con.cursor()

    print(f"# Inspection of {db}\n")

    print("## Schema\n")
    tables = [r[0] for r in cur.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    for t in tables:
        cols = cur.execute(f"PRAGMA table_info('{t}')").fetchall()
        n = cur.execute(f"SELECT COUNT(*) FROM '{t}'").fetchone()[0]
        print(f"### {t} ({n} rows)")
        for _, name, ctype, notnull, default, pk in cols:
            flags = " PK" if pk else ""
            flags += " NOT NULL" if notnull else ""
            flags += f" DEFAULT {default}" if default is not None else ""
            print(f"  - {name} {ctype}{flags}")
        print()

    print("## Differences from expected schema\n")
    diffs = False
    for t, expected_cols in EXPECTED.items():
        if t not in tables:
            print(f"  - MISSING table: {t}")
            diffs = True
            continue
        actual = {c[1] for c in cur.execute(f"PRAGMA table_info('{t}')")}
        for c in sorted(expected_cols - actual):
            print(f"  - {t}: missing column {c}")
            diffs = True
        for c in sorted(actual - expected_cols):
            print(f"  - {t}: extra column {c}")
            diffs = True
    for t in sorted(set(tables) - set(EXPECTED)):
        print(f"  - extra table: {t}")
        diffs = True
    if not diffs:
        print("  none")
    print()

    if "messages" not in tables:
        return 0

    print("## Per chat (groups end in @g.us)\n")
    rows = cur.execute(
        """
        SELECT m.chat_jid,
               COALESCE(c.name, '') AS name,
               COUNT(*) AS n,
               SUM(CASE WHEN m.is_from_me THEN 1 ELSE 0 END) AS mine,
               COUNT(DISTINCT m.sender) AS senders,
               MIN(m.timestamp), MAX(m.timestamp)
        FROM messages m LEFT JOIN chats c ON c.jid = m.chat_jid
        GROUP BY m.chat_jid
        ORDER BY (m.chat_jid LIKE '%@g.us') DESC, n DESC
        """
    ).fetchall()
    print("| group? | name | chat_jid | messages | is_from_me | distinct senders | first | last |")
    print("|---|---|---|---:|---:|---:|---|---|")
    for jid, name, n, mine, senders, tmin, tmax in rows:
        g = "yes" if jid.endswith("@g.us") else "no"
        print(f"| {g} | {name} | {jid} | {n} | {mine} | {senders} | {fmt_ts(tmin)} | {fmt_ts(tmax)} |")
    print()

    print("## Data-quality checks\n")
    checks = {
        "empty content": "SELECT COUNT(*) FROM messages WHERE content IS NULL OR content = ''",
        "media rows": "SELECT COUNT(*) FROM messages WHERE media_type IS NOT NULL AND media_type != ''",
        "sender containing '@'": "SELECT COUNT(*) FROM messages WHERE sender LIKE '%@%'",
        "sender containing ':' (device suffix)": "SELECT COUNT(*) FROM messages WHERE sender LIKE '%:%'",
        "empty sender": "SELECT COUNT(*) FROM messages WHERE sender IS NULL OR sender = ''",
    }
    for label, q in checks.items():
        try:
            print(f"  - {label}: {cur.execute(q).fetchone()[0]}")
        except sqlite3.Error as e:
            print(f"  - {label}: query failed ({e})")
    print("\n  Sample timestamp values (format check):")
    for (ts,) in cur.execute("SELECT timestamp FROM messages ORDER BY RANDOM() LIMIT 3"):
        print(f"    {ts!r}")

    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
