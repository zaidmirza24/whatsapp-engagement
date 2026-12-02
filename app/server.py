"""Local control panel for the WhatsApp analytics pipeline.

Run:  python app/server.py        (or double-click start.bat)
Open: http://127.0.0.1:8765

Listens on 127.0.0.1 only. Never sends WhatsApp messages and never calls the bridge's send API.
"""
import io
import json
import os
import shutil
import re
import socket
import subprocess
import importlib
import sys
import threading
import time
import traceback
import urllib.request
import webbrowser
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
from common import (ACCOUNTS_DIR, BRIDGE_DIR, EXPORTS, OUT, Identity, accounts, ensure_dirs,  # noqa: E402
                    get_account, load_config, new_account, open_ro, parse_db_ts, save_config)
import analyze  # noqa: E402
import build_dataset  # noqa: E402

PORT = 8765
HOST = "127.0.0.1"
EXE = BRIDGE_DIR / "whatsapp-bridge.exe"
UI = Path(__file__).resolve().parent / "index.html"
TASK_NAME = "WhatsAppAnalyticsDaily"
STARTUP_BAT = Path(os.environ.get("APPDATA", "")) / "Microsoft/Windows/Start Menu/Programs/Startup/whatsapp-analytics.bat"
ANSI = re.compile(r"\x1b\[[0-9;]*m")
QR_GLYPHS = {"█": (1, 1), "▀": (1, 0), "▄": (0, 1), " ": (0, 0)}
pipeline_lock = threading.Lock()
last_run = {"at": None, "error": None}


# ---------- bridge process ----------

def _bridge_pids():
    out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq whatsapp-bridge.exe", "/FO", "CSV", "/NH"],
                         capture_output=True, text=True, creationflags=subprocess.CREATE_NO_WINDOW).stdout
    return {int(p) for p in re.findall(r'"whatsapp-bridge\.exe","(\d+)"', out)}


def bridge_pid(acc=None):
    """PID of this account's bridge (each account's bridge writes its PID file when started)."""
    acc = acc or get_account("main")
    running = _bridge_pids()
    pid = None
    if acc.pidfile.exists():
        try:
            pid = int(acc.pidfile.read_text().strip())
        except ValueError:
            pid = None
    if pid in running:
        return pid
    if acc.id == "main":  # a bridge started before PID files existed: adopt it if no other account claims it
        claimed = set()
        for a in accounts():
            if a.id != "main" and a.pidfile.exists():
                try:
                    claimed.add(int(a.pidfile.read_text().strip()))
                except ValueError:
                    pass
        orphans = sorted(running - claimed)
        if len(orphans) == 1:
            acc.pidfile.write_text(str(orphans[0]))
            return orphans[0]
    return None


def any_bridge_running():
    return any(bridge_pid(a) for a in accounts())


def start_bridge(acc=None):
    acc = acc or get_account("main")
    if bridge_pid(acc):
        return
    if not EXE.exists():
        raise RuntimeError("whatsapp-bridge.exe not found. Build it: cd whatsapp-mcp/whatsapp-bridge; go build -o whatsapp-bridge.exe .")
    cfg = load_config()
    env = dict(os.environ, WA_DEVICE_NAME=str(cfg.get("device_name") or "WhatsApp Analytics")[:40],
               WA_AUTO_MEDIA="1" if cfg.get("auto_save_media", True) else "0",
               WA_PERSONAL="1" if cfg.get("record_personal", True) else "0",
               WA_PORT=str(acc.port))
    acc.dir.mkdir(parents=True, exist_ok=True)
    log = open(acc.log, "wb")
    flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    p = subprocess.Popen([str(EXE)], cwd=acc.dir, stdout=log, stderr=subprocess.STDOUT, env=env,
                         stdin=subprocess.DEVNULL, creationflags=flags, close_fds=True)
    acc.pidfile.write_text(str(p.pid))
    time.sleep(1.5)


def stop_bridge(acc=None):
    acc = acc or get_account("main")
    pid = bridge_pid(acc)
    if not pid:
        return
    subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
    for _ in range(20):
        if not bridge_pid(acc):
            return
        time.sleep(0.25)


def stop_all_bridges():
    for a in accounts():
        stop_bridge(a)
    # bridges started before PID files existed
    subprocess.run(["taskkill", "/IM", "whatsapp-bridge.exe", "/F"], capture_output=True,
                   creationflags=subprocess.CREATE_NO_WINDOW)


def read_log(acc=None):
    acc = acc or get_account("main")
    if not acc.log.exists():
        return []
    return [ANSI.sub("", l) for l in acc.log.read_text(encoding="utf-8", errors="replace").splitlines()]


def account_status(acc):
    lines = read_log(acc)
    pid = bridge_pid(acc)
    state = bridge_state(lines, bool(pid))
    linked = bool(acc.me())
    me = acc.me(remembered=True)  # a logged-out account still shows which number it was
    if not pid and me and not linked:
        state = "logged_out"
    return {"id": acc.id, "label": load_config().get("account_labels", {}).get(acc.id, ""),
            "phone": me.get("phone", ""), "name": me.get("name", ""),
            "running": bool(pid), "state": state, "linked": linked,
            "qr": qr_svg(lines) if state == "waiting_qr" else None}


def bridge_state(lines, running):
    if not running:
        return "stopped"
    state = "starting"
    for l in lines:
        if "Scan this QR code" in l:
            state = "waiting_qr"
        elif "Successfully authenticated" in l or "Connected to WhatsApp" in l:
            state = "connected"
        elif "Client outdated" in l:
            state = "outdated"
        elif "logged out" in l.lower() or "LoggedOut" in l:
            state = "logged_out"
        elif "Disconnected" in l:
            state = "reconnecting"
    return state


def qr_svg(lines):
    blocks, cur = [], []
    for l in lines:
        if len(l) > 20 and set(l) <= set(QR_GLYPHS) and l.strip():
            cur.append(l)
        else:
            if len(cur) > 10:
                blocks.append(cur)
            cur = []
    if len(cur) > 10:
        blocks.append(cur)
    if not blocks:
        return None
    qr = blocks[-1]
    w, h = max(len(l) for l in qr), len(qr) * 2
    rects = []
    for y, line in enumerate(qr):
        for x, ch in enumerate(line.ljust(w)):
            top, bot = QR_GLYPHS.get(ch, (0, 0))
            if not top:
                rects.append(f'<rect x="{x}" y="{2*y}" width="1" height="1"/>')
            if not bot:
                rects.append(f'<rect x="{x}" y="{2*y+1}" width="1" height="1"/>')
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w*7}" height="{h*7}" '
            f'shape-rendering="crispEdges" style="background:#fff">{"".join(rects)}</svg>')


# ---------- data ----------

def db_stats(acc=None):
    """Counts for one account, or summed over all accounts (chats counted once)."""
    accs = [acc] if acc else accounts()
    tot = {"messages": 0, "my_group_posts": 0, "receipts": 0, "reactions": 0}
    group_jids, personal_jids, firsts, lasts = set(), set(), [], []
    found = False
    for a in accs:
        if not a.messages_db.exists():
            continue
        found = True
        try:
            con = open_ro(a.messages_db)
            try:
                q = lambda s: con.execute(s).fetchone()[0]
                tot["messages"] += q("SELECT COUNT(*) FROM messages")
                tot["my_group_posts"] += q("SELECT COUNT(*) FROM messages WHERE is_from_me AND chat_jid LIKE '%@g.us'")
                tot["receipts"] += q("SELECT COUNT(*) FROM receipts")
                tot["reactions"] += q("SELECT COUNT(*) FROM reactions")
                for (j,) in con.execute("SELECT jid FROM chats"):
                    (group_jids if j.endswith("@g.us") else personal_jids).add(j)
                f, l = con.execute("SELECT MIN(timestamp), MAX(timestamp) FROM messages").fetchone()
                firsts += [t for t in [parse_db_ts(f)] if t]
                lasts += [t for t in [parse_db_ts(l)] if t]
            finally:
                con.close()
        except Exception:  # e.g. tables missing right after a fresh link
            continue
    if not found:
        return None
    return {**tot, "groups": len(group_jids), "personal_chats": len(personal_jids),
            "first": str(min(firsts))[:16] if firsts else "", "last": str(max(lasts))[:16] if lasts else ""}


def groups():
    """All chats over all linked accounts; `accounts` lists which of my accounts are in each chat."""
    cfg = load_config()
    sel = set(cfg["campaign_groups"])
    exports = {p.stem for p in EXPORTS.glob("*.txt")}
    ident = Identity(bool(cfg.get("use_contact_names")))
    chats = {}
    for a in accounts():
        if not a.messages_db.exists():
            continue
        phone = a.me(remembered=True).get("phone", "")
        try:
            con = open_ro(a.messages_db)
        except Exception:
            continue
        try:
            for r in con.execute(
                """SELECT c.jid, c.name, COUNT(m.id) n, COALESCE(SUM(m.is_from_me),0) mine,
                          MIN(m.timestamp) first, MAX(m.timestamp) last
                   FROM chats c LEFT JOIN messages m ON m.chat_jid = c.jid GROUP BY c.jid"""):
                g = chats.get(r["jid"])
                first, last = parse_db_ts(r["first"]), parse_db_ts(r["last"])
                if not g:
                    g = chats[r["jid"]] = {
                        "jid": r["jid"], "name": build_dataset.chat_name(r["jid"], r["name"], ident),
                        "messages": 0, "my_posts": 0, "type": "group" if r["jid"].endswith("@g.us") else "personal",
                        "first": None, "last": None, "selected": r["jid"] in sel,
                        "has_export": r["jid"] in exports, "accounts": []}
                # same group in two accounts = same messages; a one-to-one chat is a separate conversation per account
                g["messages"] = max(g["messages"], r["n"]) if g["type"] == "group" else g["messages"] + r["n"]
                g["my_posts"] += r["mine"]                    # each account's own posts are flagged only in its DB
                g["first"] = min([t for t in (g["first"], first) if t], default=None)
                g["last"] = max([t for t in (g["last"], last) if t], default=None)
                g["accounts"].append(phone or a.id)
                g.setdefault("by_account", {})[phone or a.id] = {
                    "messages": r["n"], "my_posts": r["mine"],
                    "first": str(first or "")[:16], "last": str(last or "")[:16]}
        except Exception:
            pass
        finally:
            con.close()
    out = sorted(chats.values(), key=lambda g: (g["type"] != "group", -g["my_posts"], -g["messages"]))
    for g in out:
        g["first"], g["last"] = str(g["first"] or "")[:16], str(g["last"] or "")[:16]
    return out


def save_export(jid, filename, body):
    if not re.fullmatch(r"[0-9\-]+@g\.us", jid or ""):
        raise ValueError("Pick a group for this export.")
    if filename.lower().endswith(".zip") or body[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(body)) as z:
            txts = [n for n in z.namelist() if n.lower().endswith(".txt")]
            if not txts:
                raise ValueError("The zip has no .txt chat file inside.")
            body = z.read(max(txts, key=lambda n: z.getinfo(n).file_size))
    text = body.decode("utf-8-sig", errors="replace")
    import parse_exports
    rows = parse_exports.parse_text(text, jid, load_config()["my_export_name"])
    if not rows:
        raise ValueError("No messages recognised in this file. Is it a WhatsApp 'Export chat' .txt?")
    ensure_dirs()
    (EXPORTS / f"{jid}.txt").write_text(text, encoding="utf-8")
    mine = sum(r["is_from_me"] for r in rows)
    return {"messages": len(rows), "mine": mine, "first": str(rows[0]["timestamp"])[:16],
            "last": str(rows[-1]["timestamp"])[:16]}


# ---------- automatic history backfill (asks your own phone for older messages) ----------

backfill_job = {"running": False, "cancel": False, "groups": [], "message": ""}


def _oldest(acc, jid):
    if not acc.messages_db.exists():
        return None, 0
    con = open_ro(acc.messages_db)
    try:
        r = con.execute("SELECT MIN(timestamp) t, COUNT(*) n FROM messages WHERE chat_jid = ?", (jid,)).fetchone()
        return parse_db_ts(r["t"]), r["n"]
    finally:
        con.close()


def _connected_accounts():
    return [a for a in accounts() if bridge_pid(a) and bridge_state(read_log(a), True) == "connected"]


def _account_for_chat(jid):
    """The connected account holding the most messages of this chat (it can ask its phone for older ones)."""
    best = None
    for a in _connected_accounts():
        n = _oldest(a, jid)[1]
        if n and (best is None or n > best[1]):
            best = (a, n)
    return best[0] if best else None


def _request_more(acc, jid, before_id="", count=50):
    import urllib.request
    req = urllib.request.Request(f"http://127.0.0.1:{acc.port}/api/backfill",
                                 data=json.dumps({"chat_jid": jid, "count": count, "before_id": before_id}).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read())


def backfill_worker(jids, until, names):
    from datetime import datetime
    from common import IST
    stop_at = datetime.strptime(until, "%Y-%m-%d").replace(tzinfo=IST) if until else None
    job = backfill_job
    job["groups"] = [{"jid": j, "name": names.get(j, j), "status": "waiting", "fetched": 0, "oldest": ""} for j in jids]
    try:
        for g in job["groups"]:
            if job["cancel"]:
                break
            acc = _account_for_chat(g["jid"])
            if acc is None:
                g["status"] = "skipped: no messages yet, or the account in this chat is not connected"
                continue
            oldest, start_n = _oldest(acc, g["jid"])
            g["oldest"] = str(oldest or "")[:10]
            g["status"] = "fetching"
            misses = 0
            for _ in range(200):  # at most ~10,000 messages per group per run
                if job["cancel"]:
                    g["status"] = "stopped"
                    break
                if stop_at and oldest <= stop_at:
                    g["status"] = "done (reached date)"
                    break
                try:
                    _request_more(acc, g["jid"])
                except Exception as e:
                    g["status"] = f"error: {e}"
                    break
                for _ in range(30):  # the phone answers within a few seconds when online
                    time.sleep(1)
                    new_oldest, n = _oldest(acc, g["jid"])
                    if new_oldest and new_oldest < oldest:
                        break
                if new_oldest and new_oldest < oldest:
                    oldest, misses = new_oldest, 0
                    g["oldest"], g["fetched"] = str(oldest)[:10], n - start_n
                    time.sleep(2)  # be gentle
                else:
                    misses += 1
                    if misses >= 2:
                        g["status"] = "done (no older messages on phone)"
                        break
            else:
                g["status"] = "paused (limit for one run; start again to continue)"
        job["message"] = "Stopped." if job["cancel"] else "Finished. Press “Refresh numbers” in Results."
    finally:
        job["running"] = False


def start_backfill(jids, until):
    if backfill_job["running"]:
        raise RuntimeError("Already fetching history.")
    if not _connected_accounts():
        raise RuntimeError("Syncing must be running and connected first (Connection tab).")
    names = {g["jid"]: g["name"] for g in groups()}
    jids = [j for j in jids if j in names] or [g["jid"] for g in groups() if g["selected"]]
    if not jids:
        raise RuntimeError("Choose at least one group (tick them on the Groups tab or here).")
    backfill_job.update(running=True, cancel=False, message="Fetching… keep your phone online with WhatsApp open or recently used.")
    threading.Thread(target=backfill_worker, args=(jids, until, names), daemon=True).start()


# ---------- device & data removal ----------

def _bridge_post(acc, path, timeout=30):
    import urllib.request, urllib.error
    req = urllib.request.Request(f"http://127.0.0.1:{acc.port}" + path, data=b"{}",
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        raise RuntimeError((json.loads(e.read() or b"{}") or {}).get("error", f"HTTP {e.code}"))
    except urllib.error.URLError:
        raise RuntimeError("Syncing is not running. Start it on the Connection tab first.")


def _bridge_get(acc, path, timeout=90):
    import urllib.request, urllib.error
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{acc.port}" + path, timeout=timeout) as r:
            return json.loads(r.read() or b"{}")
    except (urllib.error.URLError, OSError):
        return None


ARCHIVE = ROOT / "data" / "archive"


def _clear_cache():
    for f in (OUT / "messages_clean.csv", OUT / "dashboard.json"):
        if f.exists():
            f.unlink()


def device_info(acc, other=False):
    live = _bridge_get(acc, "/api/account" + ("?other=1" if other else "")) if bridge_pid(acc) else None
    linked_at = None
    if acc.session_db.exists():
        linked_at = time.strftime("%Y-%m-%d %H:%M", time.localtime(acc.session_db.stat().st_ctime))
    archives = []
    if ARCHIVE.exists():
        for d in sorted(ARCHIVE.iterdir(), reverse=True):
            if d.is_dir():
                size = sum(f.stat().st_size for f in d.rglob("*") if f.is_file())
                archives.append({"name": d.name, "size": size})
    cfg = load_config()
    return {"account": live, "id": acc.id, "linked_at": linked_at, "archives": archives, "stats": db_stats(acc),
            "device_name": cfg.get("device_name"), "auto_save_media": cfg.get("auto_save_media", True),
            "record_personal": cfg.get("record_personal", True)}


def _forget_missing_chats():
    """Untick selected chats that no longer exist in any account's data."""
    cfg = load_config()
    if cfg.get("campaign_groups"):
        have = {g["jid"] for g in groups()}
        cfg["campaign_groups"] = [j for j in cfg["campaign_groups"] if j in have]
        save_config(cfg)


def purge_other_accounts(acc):
    if not bridge_pid(acc):
        raise RuntimeError("Start syncing for this account first: it needs to ask WhatsApp which groups the account is in.")
    counts = _bridge_post(acc, "/api/purge-other-accounts", timeout=300)
    _clear_cache()
    _forget_missing_chats()
    return counts


def add_account():
    """Link one more WhatsApp account alongside the existing ones: new folder, new bridge, new QR code."""
    for a in accounts():  # reuse an extra account slot that was never linked
        if a.id != "main" and not a.session_db.exists() and not a.messages_db.exists():
            start_bridge(a)
            return a.id
    a = new_account()
    start_bridge(a)
    return a.id


def remove_account(acc, old_data):
    """Unlink an account and archive or erase its data. Extra accounts' folders are removed entirely."""
    if old_data not in ("archive", "erase"):
        raise ValueError("old_data must be archive or erase")
    if acc.id == "main":
        return switch_account(acc, old_data, relink=False)
    label = acc.me(remembered=True).get("phone", "") or acc.id
    try:
        unlink_device(acc)
    except RuntimeError:
        pass
    stop_bridge(acc)
    if old_data == "archive" and acc.store.exists():
        dest = ARCHIVE / f"{label[-4:]}_{time.strftime('%Y%m%d-%H%M%S')}"
        dest.mkdir(parents=True, exist_ok=True)
        for p in acc.store.iterdir():
            if not p.name.startswith("whatsapp.db"):
                shutil.move(str(p), str(dest / p.name))
    shutil.rmtree(acc.dir, ignore_errors=True)
    cfg = load_config()
    cfg.get("account_labels", {}).pop(acc.id, None)
    save_config(cfg)
    _clear_cache()
    _forget_missing_chats()
    return {"removed": acc.id}


def switch_account(acc, old_data, relink=True):
    """Unlink this account, deal with its data (archive / erase / keep), then (relink) show a fresh QR code."""
    if old_data not in ("archive", "erase", "keep"):
        raise ValueError("old_data must be archive, erase or keep")
    label = acc.me(remembered=True).get("phone") or "previous"
    try:
        unlink_device(acc)
    except RuntimeError:
        pass  # not running / already logged out: session files are removed anyway
    stop_bridge(acc)
    moved = 0
    if old_data in ("archive", "erase"):
        dest = ARCHIVE / f"{label[-4:] if label != 'previous' else label}_{time.strftime('%Y%m%d-%H%M%S')}"
        for p in list(acc.store.iterdir()) if acc.store.exists() else []:
            if p.name.startswith("whatsapp.db"):
                continue  # already removed by unlink
            if old_data == "archive":
                dest.mkdir(parents=True, exist_ok=True)
                shutil.move(str(p), str(dest / p.name))
            elif p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
            else:
                p.unlink()
            moved += 1
        acc.forget()  # its data is gone from reports, so its number no longer counts as mine
        _clear_cache()
        _forget_missing_chats()
    if relink:
        start_bridge(acc)
    return {"items": moved}


def delete_archive(name):
    p = (ARCHIVE / name).resolve()
    if p.parent != ARCHIVE.resolve() or not p.is_dir():
        raise ValueError("No such archive.")
    shutil.rmtree(p)


def unlink_device(acc):
    """Log out: removes this PC from the phone's Linked devices. Collected data is kept."""
    try:
        _bridge_post(acc, "/api/logout")
    finally:
        stop_bridge(acc)
        for f in acc.store.glob("whatsapp.db*"):
            f.unlink()


def purge_personal():
    """Delete personal-chat data in every account (each running bridge deletes its own)."""
    running = [a for a in accounts() if bridge_pid(a)]
    if not running:
        raise RuntimeError("Start syncing first (Connection tab): it does the deleting.")
    total = {}
    for a in running:
        for k, v in _bridge_post(a, "/api/purge-personal", timeout=120).items():
            total[k] = total.get(k, 0) + v
    _clear_cache()
    _forget_missing_chats()
    return total


def delete_everything():
    errors = []
    for a in accounts():
        if bridge_pid(a):
            try:
                _bridge_post(a, "/api/logout")
            except Exception as e:
                errors.append(f"unlink {a.me().get('phone') or a.id}: {e}")
    stop_all_bridges()
    main = get_account("main")
    for d in (main.store, ACCOUNTS_DIR, ROOT / "data"):
        if d.exists():
            shutil.rmtree(d, ignore_errors=True)
    for f in (main.log, main.pidfile):
        if f.exists():
            f.unlink()
    set_schedule(False)
    set_autostart(False)
    ensure_dirs()
    return errors


# ---------- media previews for my posts ----------

MEDIA_TYPES = {".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png", ".webp": "image/webp",
               ".mp4": "video/mp4", ".ogg": "audio/ogg", ".pdf": "application/pdf"}


def _accounts_with_message(chat_jid, msg_id):
    """Accounts whose DB has this message, the one that sent it (has the thumbnail/media key) first."""
    found = []
    for a in accounts():
        if not a.messages_db.exists():
            continue
        con = open_ro(a.messages_db)
        try:
            r = con.execute("SELECT is_from_me FROM messages WHERE chat_jid = ? AND id = ?", (chat_jid, msg_id)).fetchone()
        finally:
            con.close()
        if r:
            found.append((not r[0], a))
    return [a for _, a in sorted(found, key=lambda x: x[0])]


def media_thumb(chat_jid, msg_id):
    for a in _accounts_with_message(chat_jid, msg_id):
        con = open_ro(a.messages_db)
        try:
            cols = {r[1] for r in con.execute("PRAGMA table_info(messages)")}
            if "thumbnail" not in cols:
                continue
            r = con.execute("SELECT thumbnail FROM messages WHERE chat_jid = ? AND id = ?", (chat_jid, msg_id)).fetchone()
            if r and r[0]:
                return bytes(r[0])
        finally:
            con.close()
    return None


def media_full(chat_jid, msg_id):
    """Ask a bridge that has this message to download (or return its cached copy of) the original file."""
    accs = [a for a in _accounts_with_message(chat_jid, msg_id) if bridge_pid(a)]
    if not accs:
        raise RuntimeError("Syncing is not running for the account that has this message, so the original can't be downloaded.")
    err = None
    for acc in accs:
        try:
            return _media_full(acc, chat_jid, msg_id)
        except RuntimeError as e:
            err = e
    raise err


def _media_full(acc, chat_jid, msg_id):
    import urllib.request, urllib.error
    req = urllib.request.Request(f"http://127.0.0.1:{acc.port}/api/download",
                                 data=json.dumps({"message_id": msg_id, "chat_jid": chat_jid}).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=150) as r:  # may wait for the phone to re-upload
            d = json.loads(r.read())
    except urllib.error.HTTPError as e:
        d = json.loads(e.read() or b"{}")
    except urllib.error.URLError:
        raise RuntimeError("Syncing is not running, so the original can't be downloaded.")
    if not d.get("success"):
        msg = d.get("message", "download failed").replace("Failed to download media: ", "")
        raise RuntimeError(msg)
    p = Path(d["path"])
    if not p.is_absolute():
        p = acc.dir / p
    p = p.resolve()
    if acc.store.resolve() not in p.parents or not p.is_file():
        raise RuntimeError("unexpected media path")
    return p


def run_pipeline(week=None):
    with pipeline_lock:
        try:
            # re-load the analysis scripts so edits to them apply without restarting the control panel
            for mod in ("common", "parse_exports", "build_dataset", "analyze"):
                if mod in sys.modules:
                    importlib.reload(sys.modules[mod])
            dash = analyze.analyze(week)
            last_run.update(at=time.strftime("%Y-%m-%d %H:%M"), error=None)
            return dash
        except Exception as e:
            last_run.update(at=time.strftime("%Y-%m-%d %H:%M"), error=str(e))
            raise


# ---------- automation ----------

def schedule_status():
    r = subprocess.run(["schtasks", "/Query", "/TN", TASK_NAME, "/FO", "LIST"], capture_output=True, text=True,
                       creationflags=subprocess.CREATE_NO_WINDOW)
    if r.returncode != 0:
        return None
    m = re.search(r"Next Run Time:\s*(.+)", r.stdout)
    return m.group(1).strip() if m else "scheduled"


def set_schedule(enable, at="21:00"):
    if not enable:
        subprocess.run(["schtasks", "/Delete", "/TN", TASK_NAME, "/F"], capture_output=True,
                       creationflags=subprocess.CREATE_NO_WINDOW)
        return
    if not re.fullmatch(r"\d{2}:\d{2}", at):
        raise ValueError("Time must be HH:MM")
    bat = ROOT / "run_daily.bat"
    r = subprocess.run(["schtasks", "/Create", "/TN", TASK_NAME, "/TR", f'"{bat}"', "/SC", "DAILY", "/ST", at, "/F"],
                       capture_output=True, text=True, creationflags=subprocess.CREATE_NO_WINDOW)
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip() or r.stdout.strip())


def set_autostart(enable):
    if enable:
        pyw = Path(sys.executable).with_name("pythonw.exe")
        py = pyw if pyw.exists() else Path(sys.executable)
        STARTUP_BAT.write_text(f'@echo off\r\nstart "" "{py}" "{Path(__file__).resolve()}" --no-browser --start-bridge\r\n',
                               encoding="utf-8")
    elif STARTUP_BAT.exists():
        STARTUP_BAT.unlink()


# ---------- HTTP ----------

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False, default=str)
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _guard(self, write=False):
        # Block other websites (DNS rebinding / cross-site requests) from using this local API
        host = (self.headers.get("Host") or "").split(":")[0]
        if host not in ("127.0.0.1", "localhost"):
            self._send(403, {"error": "forbidden host"})
            return False
        if write and self.headers.get("X-WA-UI") != "1":
            self._send(403, {"error": "missing UI header"})
            return False
        return True

    def do_GET(self):
        if not self._guard():
            return
        u = urlparse(self.path)
        qs = parse_qs(u.query)
        try:
            if u.path == "/":
                return self._send(200, UI.read_text(encoding="utf-8"), "text/html; charset=utf-8")
            acc_id = (qs.get("account") or ["main"])[0]
            if u.path == "/api/status":
                accs = [account_status(a) for a in accounts()]
                return self._send(200, {
                    "accounts": accs, "bridge": accs[0],
                    "db": db_stats(), "config": load_config(), "last_run": last_run,
                    "schedule": schedule_status(), "autostart": STARTUP_BAT.exists(),
                })
            if u.path in ("/media/thumb", "/media/full"):
                chat, mid = (qs.get("chat") or [""])[0], (qs.get("id") or [""])[0]
                if not chat or not mid:
                    return self._send(400, {"error": "chat and id required"})
                if u.path == "/media/thumb":
                    t = media_thumb(chat, mid)
                    return self._send(200, t, "image/jpeg", {"Cache-Control": "max-age=86400"}) if t else self._send(404, {"error": "no thumbnail"})
                try:
                    p = media_full(chat, mid)
                except RuntimeError as e:
                    return self._send(404, {"error": str(e)})
                return self._send(200, p.read_bytes(), MEDIA_TYPES.get(p.suffix.lower(), "application/octet-stream"))
            if u.path == "/api/backfill":
                return self._send(200, {k: v for k, v in backfill_job.items() if k != "cancel"})
            if u.path == "/api/device":
                return self._send(200, device_info(get_account(acc_id), (qs.get("other") or ["0"])[0] == "1"))
            if u.path == "/api/log":
                lines = [l for l in read_log(get_account(acc_id)) if l.strip() and not set(l) <= set(QR_GLYPHS)]
                return self._send(200, {"lines": lines[-60:]})
            if u.path == "/api/groups":
                return self._send(200, groups())
            if u.path == "/api/dashboard":
                week = (qs.get("week") or [None])[0]
                cached = OUT / "dashboard.json"
                if not week and cached.exists() and (qs.get("cached") or ["0"])[0] == "1":
                    return self._send(200, cached.read_text(encoding="utf-8"))
                return self._send(200, run_pipeline(week))
            if u.path == "/api/files":
                files = sorted(OUT.glob("*"), key=lambda p: p.stat().st_mtime, reverse=True) if OUT.exists() else []
                return self._send(200, [{"name": p.name, "size": p.stat().st_size,
                                         "modified": time.strftime("%Y-%m-%d %H:%M", time.localtime(p.stat().st_mtime))}
                                        for p in files if p.is_file()])
            if u.path.startswith("/files/"):
                name = unquote(u.path[len("/files/"):])
                p = (OUT / name).resolve()
                if p.parent != OUT.resolve() or not p.is_file():
                    return self._send(404, {"error": "not found"})
                ctype = {".csv": "text/csv", ".md": "text/markdown", ".json": "application/json"}.get(p.suffix, "application/octet-stream")
                return self._send(200, p.read_bytes(), ctype + "; charset=utf-8",
                                  {"Content-Disposition": f'attachment; filename="{p.name}"'})
            self._send(404, {"error": "not found"})
        except Exception as e:
            traceback.print_exc()
            self._send(500, {"error": str(e)})

    def do_POST(self):
        if not self._guard(write=True):
            return
        u = urlparse(self.path)
        qs = parse_qs(u.query)
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        try:
            data = json.loads(body) if body and self.headers.get("Content-Type", "").startswith("application/json") else {}
            acc = get_account(str(data.get("account") or (qs.get("account") or ["main"])[0]))
            if u.path == "/api/bridge/start":
                start_bridge(acc)
            elif u.path == "/api/bridge/start-all":
                for a in accounts():
                    if a.me():  # linked accounts only (a logged-out one would just show a QR code)
                        start_bridge(a)
            elif u.path == "/api/bridge/stop":
                stop_bridge(acc)
            elif u.path == "/api/device/unlink":
                unlink_device(acc)
            elif u.path == "/api/account/add":
                return self._send(200, {"ok": True, "account": add_account()})
            elif u.path == "/api/account/remove":
                return self._send(200, {"ok": True, **remove_account(acc, data.get("old_data", "archive"))})
            elif u.path == "/api/account/label":
                cfg = load_config()
                cfg.setdefault("account_labels", {})[acc.id] = str(data.get("label", "")).strip()[:40]
                save_config(cfg)
            elif u.path == "/api/data/purge-personal":
                return self._send(200, {"ok": True, "deleted": purge_personal()})
            elif u.path == "/api/data/delete-all":
                if data.get("confirm") != "DELETE":
                    raise ValueError("Type DELETE to confirm.")
                return self._send(200, {"ok": True, "warnings": delete_everything()})
            elif u.path == "/api/bridge/relink":
                # Logs out properly (removes it from the phone), keeps collected messages, shows a new QR.
                switch_account(acc, "keep")
            elif u.path == "/api/device/switch":
                return self._send(200, {"ok": True, **switch_account(acc, data.get("old_data", "archive"))})
            elif u.path == "/api/device/settings":
                cfg = load_config()
                if "device_name" in data:
                    cfg["device_name"] = (str(data["device_name"]).strip() or "WhatsApp Analytics")[:40]
                for k in ("auto_save_media", "record_personal"):
                    if k in data:
                        cfg[k] = bool(data[k])
                save_config(cfg)
                if data.get("restart"):  # settings are read by each bridge at start
                    for a in accounts():
                        if bridge_pid(a):
                            stop_bridge(a)
                            start_bridge(a)
            elif u.path == "/api/data/purge-other-accounts":
                return self._send(200, {"ok": True, "deleted": purge_other_accounts(acc)})
            elif u.path == "/api/archive/delete":
                delete_archive(str(data.get("name", "")))
            elif u.path == "/api/quit":  # a newer copy of the control panel is taking over (bridges keep running)
                threading.Timer(0.3, lambda: (self.server.shutdown(), self.server.server_close(), os._exit(0))).start()
            elif u.path == "/api/config":
                cfg = load_config()
                for k in ("my_export_name", "campaign_groups", "reply_window_hours", "use_contact_names"):
                    if k in data:
                        cfg[k] = data[k]
                save_config(cfg)
            elif u.path == "/api/export":
                return self._send(200, save_export((qs.get("jid") or [""])[0], (qs.get("name") or [""])[0], body))
            elif u.path == "/api/export/delete":
                jid = data.get("jid", "")
                p = EXPORTS / f"{jid}.txt"
                if re.fullmatch(r"[0-9\-]+@g\.us", jid) and p.exists():
                    p.unlink()
            elif u.path == "/api/backfill/start":
                start_backfill(data.get("jids") or [], data.get("until") or "")
            elif u.path == "/api/backfill/stop":
                backfill_job["cancel"] = True
            elif u.path == "/api/run":
                dash = run_pipeline(data.get("week"))
                return self._send(200, {"ok": True, "posts": len(dash["posts"]), "week": dash["week"]})
            elif u.path == "/api/schedule":
                set_schedule(bool(data.get("enable")), data.get("time", "21:00"))
            elif u.path == "/api/autostart":
                set_autostart(bool(data.get("enable")))
            else:
                return self._send(404, {"error": "not found"})
            self._send(200, {"ok": True})
        except Exception as e:
            traceback.print_exc()
            self._send(400, {"error": str(e)})


class Server(ThreadingHTTPServer):
    # On Windows SO_REUSEADDR lets a second copy bind the same port and silently keep serving old code; forbid that.
    allow_reuse_address = os.name != "nt"

    def server_bind(self):
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()


def port_in_use():
    with socket.socket() as s:
        s.settimeout(0.5)
        return s.connect_ex((HOST, PORT)) == 0


def main():
    ensure_dirs()
    if "--start-bridge" in sys.argv:
        for a in accounts():
            if a.me():  # linked accounts only (a logged-out one would just show a QR code)
                try:
                    start_bridge(a)
                except Exception as e:
                    print(f"Could not start bridge for {a.id}:", e)
    srv = None
    for attempt in range(2):
        try:
            srv = Server((HOST, PORT), Handler)
            break
        except OSError:
            if attempt:
                break
            # An older copy (e.g. the one started at login) holds the port: ask it to quit so this, possibly newer, code serves
            print("Control panel already running: replacing it with this copy…")
            try:
                req = urllib.request.Request(f"http://{HOST}:{PORT}/api/quit", data=b"{}", method="POST",
                                             headers={"X-WA-UI": "1", "Content-Type": "application/json"})
                urllib.request.urlopen(req, timeout=3).read()
            except Exception:
                pass
            for _ in range(20):
                time.sleep(0.25)
                if not port_in_use():
                    break
    if srv is None:
        print(f"Could not take over port {PORT}. Opening the running copy at http://{HOST}:{PORT}")
        if "--no-browser" not in sys.argv:
            webbrowser.open(f"http://{HOST}:{PORT}")
        return
    print(f"WhatsApp Analytics running at http://{HOST}:{PORT}  (Ctrl+C to quit; the bridge keeps running)")
    if "--no-browser" not in sys.argv:
        threading.Timer(0.8, lambda: webbrowser.open(f"http://{HOST}:{PORT}")).start()
    srv.serve_forever()


if __name__ == "__main__":
    main()
