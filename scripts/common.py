"""Shared paths, config, timezone and read-only database helpers."""
import json
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BRIDGE_DIR = ROOT / "whatsapp-mcp" / "whatsapp-bridge"
STORE = BRIDGE_DIR / "store"
MESSAGES_DB = STORE / "messages.db"
SESSION_DB = STORE / "whatsapp.db"
DATA = ROOT / "data"
EXPORTS = DATA / "exports"
OUT = DATA / "out"
CONFIG = DATA / "config.json"

ACCOUNTS_DIR = BRIDGE_DIR / "accounts"  # extra linked accounts: accounts/acc2, accounts/acc3, …

IST = timezone(timedelta(hours=5, minutes=30))  # Asia/Kolkata has no DST


class Account:
    """One linked WhatsApp account = one bridge process with its own folder, databases and port.

    'main' is the original setup (whatsapp-bridge/store, port 8080); extra accounts live in accounts/accN (port 8079+N).
    """

    def __init__(self, aid: str):
        self.id = aid
        if aid == "main":
            self.dir, self.port = BRIDGE_DIR, 8080
        else:
            n = int(aid[3:])
            self.dir, self.port = ACCOUNTS_DIR / aid, 8079 + n
        self.store = self.dir / "store"
        self.messages_db = self.store / "messages.db"
        self.session_db = self.store / "whatsapp.db"
        self.log = self.dir / "bridge.log"
        self.pidfile = self.dir / "bridge.pid"

    @property
    def idfile(self):
        return self.dir / "account.json"

    def me(self, remembered: bool = False) -> dict:
        """Phone number and profile name of the linked account, read from the session DB (identity columns only).

        The last seen identity is remembered in account.json, so data collected before a logout still knows
        which of my accounts it belongs to (remembered=True returns it when the account is no longer linked).
        """
        r = None
        if self.session_db.exists():
            try:
                con = open_ro(self.session_db)
                try:
                    r = con.execute("SELECT jid, lid, push_name FROM whatsmeow_device LIMIT 1").fetchone()
                finally:
                    con.close()
            except sqlite3.Error:
                r = None
        if r:
            cur = {"phone": _user(r["jid"]), "lid": _user(r["lid"] or ""), "name": r["push_name"] or ""}
            try:
                if not self.idfile.exists() or json.loads(self.idfile.read_text(encoding="utf-8")) != cur:
                    self.idfile.write_text(json.dumps(cur), encoding="utf-8")
            except (OSError, ValueError):
                pass
            return cur
        if remembered and self.idfile.exists():
            try:
                return json.loads(self.idfile.read_text(encoding="utf-8"))
            except ValueError:
                pass
        if remembered and self.log.exists():  # logged out before account.json existed: the pairing line names it
            m = re.findall(r"Successfully paired (\d+)", self.log.read_text(encoding="utf-8", errors="replace"))
            if m:
                return {"phone": m[-1], "lid": "", "name": ""}
        return {}

    def forget(self):
        if self.idfile.exists():
            self.idfile.unlink()


def accounts() -> list[Account]:
    out = [Account("main")]
    if ACCOUNTS_DIR.exists():
        extra = [d.name for d in ACCOUNTS_DIR.iterdir() if d.is_dir() and re.fullmatch(r"acc\d+", d.name)]
        out += [Account(a) for a in sorted(extra, key=lambda a: int(a[3:]))]
    return out


def get_account(aid: str) -> Account:
    for a in accounts():
        if a.id == aid:
            return a
    raise ValueError(f"Unknown account {aid!r}")


def new_account() -> Account:
    used = {int(a.id[3:]) for a in accounts() if a.id != "main"}
    n = 2
    while n in used:
        n += 1
    a = Account(f"acc{n}")
    a.store.mkdir(parents=True, exist_ok=True)
    return a

DEFAULT_CONFIG = {
    "my_export_name": "",        # your name as it appears in exported .txt chats
    "campaign_groups": [],       # chat JIDs to report on; empty = all groups
    "reply_window_hours": 24,    # replies counted until your next post, capped at this
    "use_contact_names": False,  # False = only WhatsApp profile names, never names from my phone's address book
    "device_name": "WhatsApp Analytics",  # name shown on the phone under Linked devices (set when the QR is scanned)
    "auto_save_media": True,     # download my own images/videos as soon as they are posted
    "record_personal": True,     # also record one-to-one chats (groups are always recorded)
}


def ensure_dirs():
    for d in (EXPORTS, OUT):
        d.mkdir(parents=True, exist_ok=True)


def load_config() -> dict:
    ensure_dirs()
    cfg = dict(DEFAULT_CONFIG)
    if CONFIG.exists():
        cfg.update(json.loads(CONFIG.read_text(encoding="utf-8")))
    return cfg


def save_config(cfg: dict):
    ensure_dirs()
    CONFIG.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")


def open_ro(path: Path) -> sqlite3.Connection:
    """Read-only connection. These databases belong to the bridge; we never write to them."""
    con = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=10)
    con.row_factory = sqlite3.Row
    return con


def parse_db_ts(value) -> datetime | None:
    if not value:
        return None
    s = str(value).replace("Z", "+00:00")
    # Go may write fractional seconds with >6 digits or a trailing zone name: trim to what Python accepts
    if " m=" in s:
        s = s.split(" m=")[0]
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        try:
            dt = datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        except ValueError:
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(IST)


class Identity:
    """Maps WhatsApp IDs (phone numbers and LIDs) to one canonical id and a display name.

    Reads only the identity tables of the bridge's session DB, never the key material.
    """

    def __init__(self, use_contact_names: bool = False):
        """Merges every linked account: 'me' = any of my linked numbers."""
        self.lid_to_pn: dict[str, str] = {}
        self.names: dict[str, str] = {}
        self.me: set[str] = set()
        self.my_accounts: dict[str, str] = {}  # my phone number -> profile name
        self.pns: set[str] = set()  # ids known to be phone numbers (not LIDs)
        for acc in accounts():
            if acc.session_db.exists():
                try:
                    self._load(acc.session_db, use_contact_names)
                except sqlite3.Error:
                    pass  # e.g. a brand-new account whose tables don't exist yet
            known = acc.me(remembered=True)  # still counts as mine after that account was logged out
            if known.get("phone"):
                self.me.add(known["phone"])
                self.my_accounts.setdefault(known["phone"], known.get("name", ""))
                if known.get("lid"):
                    self.me.add(known["lid"])
                    self.lid_to_pn.setdefault(known["lid"], known["phone"])
        self.me |= {self.lid_to_pn.get(m, m) for m in list(self.me)}

    def _load(self, session_db, use_contact_names):
        con = open_ro(session_db)
        try:
            for r in con.execute("SELECT jid, push_name FROM whatsmeow_device"):
                self.my_accounts[_user(r["jid"])] = r["push_name"] or ""
            for r in con.execute("SELECT lid, pn FROM whatsmeow_lid_map"):
                self.lid_to_pn[_user(r["lid"])] = _user(r["pn"])
                self.pns.add(_user(r["pn"]))
            for r in con.execute("SELECT jid, lid FROM whatsmeow_device"):
                for j in (r["jid"], r["lid"]):
                    if j:
                        self.me.add(_user(j))
            for r in con.execute(
                "SELECT their_jid, first_name, full_name, push_name, business_name FROM whatsmeow_contacts"
            ):
                if use_contact_names:
                    name = r["full_name"] or r["first_name"] or r["business_name"] or r["push_name"]
                else:  # public WhatsApp profile name only
                    name = r["push_name"] or r["business_name"]
                if name:
                    self.names.setdefault(_user(r["their_jid"]), name)
                if (r["their_jid"] or "").endswith("@s.whatsapp.net"):
                    self.pns.add(_user(r["their_jid"]))
        finally:
            con.close()

    def canon(self, user: str) -> str:
        user = _user(user or "")
        return self.lid_to_pn.get(user, user)

    def name(self, user: str) -> str:
        u = self.canon(user)
        return self.names.get(u) or self.names.get(_user(user or "")) or u

    def phone(self, user: str) -> str:
        """Phone number, or '' when only an unmapped LID is known (WhatsApp hides the number)."""
        u = self.canon(user)
        return u if u in self.pns or u in self.my_accounts else ""

    def is_me(self, user: str) -> bool:
        return self.canon(user) in self.me


def _user(jid: str) -> str:
    """'9198..:12@s.whatsapp.net' -> '9198..'"""
    return jid.split("@")[0].split(":")[0] if jid else ""
