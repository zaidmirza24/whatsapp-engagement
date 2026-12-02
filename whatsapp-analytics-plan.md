# WhatsApp Campaign Analytics: Plan

## Goal
Capture my WhatsApp group messages (e.g. 10 campaign groups) locally, turn them into clean LLM-ready files, and produce a daily/weekly report on how my posts perform. Everything is coded by us. No Claude MCP connection to WhatsApp is needed.

## Folder layout
```
wa-analytics/
  CLAUDE.md
  whatsapp-mcp/           <- cloned repo (only the Go bridge is used)
  data/
    exports/              <- WhatsApp "Export chat" .txt files (older history)
    out/                  <- generated CSV / Markdown / report files
  scripts/
    inspect_db.py
    parse_exports.py
    build_dataset.py
    analyze.py
    run_daily.sh
  .gitignore              <- must include whatsapp-mcp/whatsapp-bridge/store/ and data/
```

## One-time setup (manual)
1. Install Go and Python 3. On Windows: `go env -w CGO_ENABLED=1` and install a C compiler (e.g. MSYS2).
2. `git clone https://github.com/lharries/whatsapp-mcp.git`
3. In a separate terminal that stays open: `cd whatsapp-mcp/whatsapp-bridge && go run main.go`
4. Scan the QR code with WhatsApp on the phone. Re-authenticate roughly every 20 days.
5. Export older history: in each group, Export chat > Without media. Save the .txt files into `data/exports/`.

The bridge writes to `whatsapp-bridge/store/messages.db` (tables: `chats(jid, name, last_message_time)` and `messages(id, chat_jid, sender, content, timestamp, is_from_me, media_type, ...)`).

## Plan (build in this order, confirm each step before the next)
1. **Inspect.** Read-only look at `messages.db`: real schema, row counts, min/max timestamp per group. Report anything that differs from the schema above.
2. **Export parser** (`parse_exports.py`). Parse WhatsApp .txt exports (both date formats, multi-line messages, system lines) into the same columns as the database: group, sender, timestamp, content, is_from_me.
3. **Build dataset** (`build_dataset.py`). Merge database + exports, dedupe (same group + timestamp + sender + content), normalize sender, flag my posts, convert times to Asia/Kolkata. Output `data/out/messages_clean.csv`.
4. **Link tracking column.** Extract URLs from my posts into a `link` column so link-shortener clicks can be matched per post/group later.
5. **Analytics** (`analyze.py`), per group per week:
   - My post count, posting hours
   - Replies received after each of my posts (before my next post in that group)
   - Unique responders, reply rate, time to first reply
   - Most/least active groups and best posting times
6. **Outputs.**
   - `data/out/summary_<week>.md`, `data/out/posts_<week>.csv`, `data/out/report_<week>.md`
   - Keep each file small enough to fit in an LLM context window.
7. **Automate.** `run_daily.sh` re-runs steps 3 to 6. Schedule with cron / Task Scheduler.
8. **Tests and checks.** Sanity-check counts against a few groups manually.

## Definition of done
- One command produces a clean merged CSV and a weekly per-group report from fresh data.
- No outgoing messages, no database writes, nothing private leaves the machine.
