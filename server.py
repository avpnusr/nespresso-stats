#!/usr/bin/env python3
"""Nespresso capsule inventory dashboard (Vertuo and Original Line).

Stdlib only: http.server + sqlite3 + json. No dependencies, no build step.

Run:  python3 server.py           → http://127.0.0.1:8787
Test: python3 server.py --selftest
"""
from __future__ import annotations

import difflib
import ast
import hmac
import ipaddress
import json
import math
import mimetypes
import os
import re
import sqlite3
import sys
import tempfile
import threading
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socketserver import TCPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

mimetypes.add_type("application/manifest+json", ".webmanifest")  # Alpine's mime db lacks it

ROOT = Path(__file__).resolve().parent
DB_PATH = Path(os.environ.get("NESPRESSO_DB", ROOT / "data" / "nespresso.db"))
CATALOG = ROOT / "capsules.json"
INDEX = ROOT / "static" / "index.html"

# The store renamed its Original Line capsules in 2026 ("Ispirazione Firenze Arpeggio" is now
# just "Arpeggio"). One migration renames the inventory rows to match; capsules the store
# delisted are not in here and simply keep the name the owner already has.
CATALOGUE_RENAMES = {
    "Ispirazione Ristretto Italiano": "Ristretto",
    "Ispirazione Ristretto Decaffeinato": "Ristretto Decaffeinato",
    "Ispirazione Palermo Kazaar": "Kazaar",
    "Ispirazione Firenze Arpeggio": "Arpeggio",
    "Ispirazione Genova Livanto": "Livanto",
    "Decaffeinato Volluto": "Volluto Decaffeinato",
    "Vienna Linizio Lungo": "Vienna Lungo",
    "Tokyo Vivalto Lungo": "Tokyo Lungo",
    "Stockholm Fortissio Lungo": "Stockholm Lungo",
    "Cape Town Envivo Lungo": "Cape Town Lungo",
    "Master Origins Colombia": "Colombia",
    "Master Origins India": "India",
    "Master Origins Indonesia": "Indonesia",
    "Master Origins Nicaragua": "Nicaragua",
    "Master Origins Kahawa ya Congo": "Kahawa Ya Congo",
}
HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8787"))
# The dashboard's *name* when it is browsed as one (behind a proxy it keeps Host, or the
# proxy rewrites it and sends X-Forwarded-Host). A name not in this allowlist is refused
# on /api/* — see host_allowed for why that closes DNS rebinding.
PUBLIC_HOST = os.environ.get("PUBLIC_HOST", "").strip().lower()
# X-Forwarded-Host is a client header: only a proxy that *overwrites* it makes it worth
# anything, so it is honoured only from an address listed here (comma-separated proxy
# IPs/CIDRs). Off by default — a page that rebinds its own name onto this box must not
# hand us a Host we accept, and the peer address is the one thing it cannot forge.
TRUST_PROXY = os.environ.get("TRUST_PROXY", "").strip()


def _proxy_nets(value: str) -> list:
    nets = []
    for item in value.split(","):
        item = item.strip()
        if not item:
            continue
        try:
            nets.append(ipaddress.ip_network(item, strict=False))
        except ValueError:
            print(f"TRUST_PROXY: ignoring {item!r} — expected a proxy IP or CIDR",
                  file=sys.stderr)
    return nets


TRUSTED_PROXIES = _proxy_nets(TRUST_PROXY)
if TRUST_PROXY and not TRUSTED_PROXIES:
    print("TRUST_PROXY names no proxy address; X-Forwarded-Host is ignored", file=sys.stderr)
# When set, every /api route wants `Authorization: Bearer <token>` (401 otherwise);
# when empty, the usual LAN-trust model applies and nothing changes.
AUTH_TOKEN = os.environ.get("AUTH_TOKEN", "")

# Capsule systems ("lines"). The machine is configured as exactly one of them, which decides
# the cup sizes it brews, the capsules the dashboard shows, and what the hardware can report:
# a Vertuo machine scans the pod's barcode, an Original Line machine cannot.
FAMILIES = {
    "vertuo": ["Espresso", "Double Espresso", "Gran Lungo", "Mug", "Alto", "Carafe", "Alto XL"],
    "original": ["Ristretto", "Espresso", "Lungo"],
}
LINE_LABELS = {"vertuo": "Vertuo", "original": "Original"}
DEFAULT_LINE = "vertuo"

# Every pod prints its cup size, so those words can never identify one on their own (see the
# single-word fallback in capsule_names_in): "ESPRESSO" alone is not the Festive Espresso.
FAMILY_WORDS = {w for fams in FAMILIES.values() for f in fams for w in f.lower().split()}

# Recurring upkeep: task -> (label, default interval in days). Cleaning every 10 days,
# descaling roughly every 3 months. The interval is editable in the Machine dialog and
# stored as a `<task>_days` setting; these values are the fallback when none is set.
MAINTENANCE = {"clean": ("Cleaning", 10), "descale": ("Descaling", 90)}

# Optional vision backend (any OpenAI-compatible endpoint). When unset, identification
# falls back to colour ranking only.
VISION_BASE_URL = os.environ.get("VISION_BASE_URL", "").rstrip("/")
VISION_MODEL = os.environ.get("VISION_MODEL", "")
VISION_API_KEY = os.environ.get("VISION_API_KEY", "ollama")
FAMILY_ALIASES = {
    "espresso": "Espresso", "espresso lungo": "Espresso",
    "double espresso": "Double Espresso", "doppio": "Double Espresso",
    "gran lungo": "Gran Lungo", "lungo": "Gran Lungo",
    "mug": "Mug", "coffee": "Mug",
    "alto": "Alto", "alto xl": "Alto XL",
    "carafe": "Carafe", "pour over": "Carafe",
    # Nespresso cloud lastCoffeeFamilyID values
    "1": "Espresso", "2": "Double Espresso", "3": "Gran Lungo",
    "4": "Mug", "5": "Alto", "6": "Carafe", "7": "Alto XL",
}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# A bare "Lungo" is the Original Line's long cup (110 ml); Vertuo's long cup is a Gran Lungo,
# which is what the shared alias resolves to. Without the override an Original machine would
# report a cup size its line does not have.
FAMILY_ALIASES_BY_LINE = {
    "original": {"lungo": "Lungo", "espresso lungo": "Lungo",
                 "café": "Espresso", "caffe": "Espresso"},
}


def valid_line(value) -> str:
    return value if value in FAMILIES else DEFAULT_LINE


def machine_line(conn) -> str:
    """The configured capsule system. Every line-scoped decision reads it from here."""
    return valid_line(get_setting(conn, "machine_line", DEFAULT_LINE))


def entry_line(entry: dict) -> str:
    """A catalogue entry's line; the Vertuo entries predate the field and have none."""
    return valid_line(entry.get("line"))


def normalize_family(value, line: str = DEFAULT_LINE) -> str:
    if value is None:
        return "Unknown"
    key = str(value).strip().lower()
    return (FAMILY_ALIASES_BY_LINE.get(line, {}).get(key) or FAMILY_ALIASES.get(key)
            or str(value).strip().title())


def connect(path=DB_PATH) -> sqlite3.Connection:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    # Threads of ThreadingHTTPServer share the db file; wait instead of erroring on
    # a writer, and let readers proceed while a write commits.
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def init_db(conn: sqlite3.Connection, seed_path: Path = CATALOG) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS capsules (
            id        INTEGER PRIMARY KEY AUTOINCREMENT,
            name      TEXT NOT NULL,
            sku       TEXT NOT NULL DEFAULT '',
            family    TEXT NOT NULL,
            color     TEXT NOT NULL DEFAULT '#6b4f3a',
            image     TEXT NOT NULL DEFAULT '',
            count     INTEGER NOT NULL DEFAULT 0,
            notes     TEXT NOT NULL DEFAULT '',
            price     REAL NOT NULL DEFAULT 0,
            threshold INTEGER NOT NULL DEFAULT 2,
            intensity INTEGER NOT NULL DEFAULT 0,
            line      TEXT NOT NULL DEFAULT 'vertuo'
        );
        CREATE TABLE IF NOT EXISTS brews (
            id         INTEGER PRIMARY KEY AUTOINCREMENT,
            capsule_id INTEGER,
            family     TEXT,
            ts         TEXT NOT NULL,
            source     TEXT NOT NULL,
            delta      INTEGER NOT NULL DEFAULT -1,
            line       TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS settings (
            key   TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
        """
    )
    migrate(conn)
    for key, value in (("machine_name", "My Vertuo"), ("machine_model", "Vertuo"),
                       ("machine_line", DEFAULT_LINE),
                       ("machine_image", ""), ("sleeve_size", "10")):
        conn.execute("INSERT OR IGNORE INTO settings VALUES (?, ?)", (key, value))
    if conn.execute("SELECT COUNT(*) FROM capsules").fetchone()[0] == 0 and seed_path.exists():
        seed = json.loads(seed_path.read_text())
        conn.executemany(
            "INSERT INTO capsules (name, sku, family, color, image, intensity, special, line)"
            " VALUES (:name, :sku, :family, :color, :image, :intensity, :special, :line)",
            [{**c, "image": c.get("image", ""), "sku": c.get("sku", ""),
              "intensity": c.get("intensity", 0),
              "special": 1 if c.get("special") else 0, "line": entry_line(c)} for c in seed],
        )
    # A fresh seed (every count 0, no brews) gets the first-run stock-take; an install that
    # already has stock or history is marked set up so the dialog never appears on upgrade.
    if not conn.execute("SELECT 1 FROM settings WHERE key = 'setup_done'").fetchone() and (
        conn.execute("SELECT 1 FROM capsules WHERE count > 0 LIMIT 1").fetchone()
        or conn.execute("SELECT 1 FROM brews LIMIT 1").fetchone()
    ):
        conn.execute("INSERT INTO settings VALUES ('setup_done', '1')")
    conn.commit()


def repair_nonfinite(conn: sqlite3.Connection) -> None:
    """Zero every numeric value SQLite stores as ±inf. No finite double exceeds 1e308, so the
    bound selects infinity only — and it must run after a restore too: numeric affinity turns
    the *string* "9e999" into REAL inf, where the JSON parse hooks never see it."""
    for table, cols in (("capsules", ("price", "count", "threshold", "intensity")),
                        ("brews", ("delta",))):
        for col in cols:
            # a crafted backup can put a non-numeric string into an INTEGER-affinity column;
            # undo_brew would then raise TypeError and drop the connection
            conn.execute(f"UPDATE {table} SET {col} = 0 WHERE abs({col}) > 1e308"
                         f" OR typeof({col}) NOT IN ('integer', 'real')")


def migrate(conn: sqlite3.Connection) -> None:
    """Add columns introduced after the first release (old DBs)."""
    capsule_cols = {r[1] for r in conn.execute("PRAGMA table_info(capsules)")}
    if "line" not in capsule_cols:
        # Everything an older install holds was Vertuo (the only line back then) → default is
        # the correct backfill; only the catalogue's new Original entries carry a line.
        conn.execute("ALTER TABLE capsules ADD COLUMN line TEXT NOT NULL DEFAULT 'vertuo'")
    if "price" not in capsule_cols:
        conn.execute("ALTER TABLE capsules ADD COLUMN price REAL NOT NULL DEFAULT 0")
    if "threshold" not in capsule_cols:
        conn.execute("ALTER TABLE capsules ADD COLUMN threshold INTEGER NOT NULL DEFAULT 2")
    if "intensity" not in capsule_cols:
        conn.execute("ALTER TABLE capsules ADD COLUMN intensity INTEGER NOT NULL DEFAULT 0")
        # Backfill once, so an existing install gets the catalogue's intensities instead of
        # needing a destructive re-seed. Rows the owner later sets to 0 are left alone.
        if CATALOG.exists():
            for c in json.loads(CATALOG.read_text()):
                if c.get("intensity"):
                    conn.execute(
                        "UPDATE capsules SET intensity = ? WHERE name = ? AND intensity = 0",
                        (c["intensity"], c["name"]),
                    )
    if "special" not in capsule_cols:
        conn.execute("ALTER TABLE capsules ADD COLUMN special INTEGER NOT NULL DEFAULT 0")
    if "sku" not in capsule_cols:
        conn.execute("ALTER TABLE capsules ADD COLUMN sku TEXT NOT NULL DEFAULT ''")
        backfill_skus(conn)
    elif CATALOG.exists():
        # The catalogue picked up skus after this install launched (capsules the store had
        # delisted when the owner added them) — stamp them onto the still-blank rows.
        fill_empty_skus(conn)
    brew_cols = {r[1] for r in conn.execute("PRAGMA table_info(brews)")}
    if "delta" not in brew_cols:
        conn.execute("ALTER TABLE brews ADD COLUMN delta INTEGER NOT NULL DEFAULT -1")
    if "line" not in brew_cols:
        # A pending brew has no capsule to ask for its line, so it is stamped when logged;
        # without it the row would show up on the other line after a machine switch.
        conn.execute("ALTER TABLE brews ADD COLUMN line TEXT NOT NULL DEFAULT ''")
        conn.execute(
            "UPDATE brews SET line = COALESCE((SELECT line FROM capsules WHERE id = brews.capsule_id), '')"
            " WHERE capsule_id IS NOT NULL")
    # An older release accepted a non-finite price, and a crafted backup could have carried
    # inf in any numeric column; neither is JSON, and one of them freezes /api/state for good.
    repair_nonfinite(conn)
    conn.commit()


def _catalogue_skus() -> dict[tuple[str, str], str]:
    """(name, line) -> sku from the catalogue. Keyed by line as well as name: Colombia and
    Kahawa Ya Congo exist on both lines, so a name-only match would stamp one line's capsule
    with the other line's sku."""
    if not CATALOG.exists():
        return {}
    return {(c["name"], entry_line(c)): c["sku"] for c in json.loads(CATALOG.read_text())
            if c.get("sku")}


def backfill_skus(conn: sqlite3.Connection, commit: bool = True) -> None:
    """One-time for DBs that predate the sku column: stamp each row with the catalogue sku it
    belongs to and rename the rows whose store name changed. A row only gains a sku while it is
    blank, and a rename never lands on a name the owner already uses (the catalogue is the
    source of both the new name and its sku)."""
    if not CATALOG.exists():
        return
    # A rename is line-scoped: both lines share names (Colombia, Kahawa Ya Congo), so the
    # collision check must not let one line's row block the other line's rename.
    for old, new in CATALOGUE_RENAMES.items():
        for (name, line), sku in _catalogue_skus().items():
            if name != new:
                continue
            conn.execute(
                "UPDATE capsules SET name = ?, sku = ? WHERE name = ? AND sku = '' AND line = ?"
                " AND NOT EXISTS (SELECT 1 FROM capsules WHERE name = ? AND line = ?)",
                (new, sku, old, line, new, line),
            )
    fill_empty_skus(conn, commit)


def fill_empty_skus(conn: sqlite3.Connection, commit: bool = True) -> None:
    """Stamp a row that still has no sku, whenever the catalogue learned it (e.g. a capsule
    the store had delisted when the owner added it). Never overwrites a set sku.
    commit=False for /api/import, whose transaction must stay all-or-nothing."""
    for (name, line), sku in _catalogue_skus().items():
        conn.execute("UPDATE capsules SET sku = ? WHERE name = ? AND line = ? AND sku = ''",
                     (sku, name, line))
    if commit:
        conn.commit()


# --------------------------------------------------------------------------- logic

def dec(conn, capsule_id: int, delta: int = -1) -> int:
    """Apply a stock change, clamped at 0, and return what actually changed. Callers log the
    returned value: undoing a brew that hit 0 must not invent stock that never existed."""
    row = conn.execute("SELECT count FROM capsules WHERE id = ?", (capsule_id,)).fetchone()
    if row is None:
        return 0
    applied = max(delta, -max(0, row["count"])) if delta < 0 else delta
    conn.execute(
        "UPDATE capsules SET count = MAX(0, count + ?) WHERE id = ?", (delta, capsule_id)
    )
    return applied


def log_brew(conn, capsule_id, family, source, ts=None, delta=-1, line=None) -> int:
    if line is None:  # the capsule's line wins; a capsule-less brew belongs to the line in use
        row = conn.execute("SELECT line FROM capsules WHERE id = ?", (capsule_id,)).fetchone() \
            if capsule_id else None
        line = row["line"] if row else machine_line(conn)
    cur = conn.execute(
        "INSERT INTO brews (capsule_id, family, ts, source, delta, line) VALUES (?, ?, ?, ?, ?, ?)",
        (capsule_id, family, ts or now_iso(), source, delta, line),
    )
    return cur.lastrowid


def brew_detected(conn, family, source="auto", capsule=None, line=None) -> dict:
    """A machine (or a Stream Deck key) reported a brew. An exact capsule name wins — a key
    knows which pod it was — otherwise fall back to `family`: decrement if unambiguous, else
    queue it. The name is matched like a photo read, so 'Intenso' or a typo both work.
    A family the machine's line doesn't have (an Original Line machine reports no cup size at
    all) queues a pending without one, so the dashboard can offer the line's whole stock."""
    if source in MAINTENANCE:  # a reported brew must not pose as an upkeep event
        source = "auto"
    line = valid_line(line or machine_line(conn))
    if capsule:
        hit = match_capsule(conn, capsule, line)
        if hit:  # known capsule name, no family guessing needed
            delta = dec(conn, hit["id"])
            log_brew(conn, hit["id"], hit["family"], source, delta=delta)
            conn.commit()
            return {"action": "decremented", "family": hit["family"], "capsule": hit["name"]}
    fam = normalize_family(family, line)
    if fam not in FAMILIES[line]:
        # No usable cup size — the machine (or the caller) told us nothing this line can brew.
        return _queue_unknown(conn, line, source)
    rows = conn.execute(
        "SELECT id, name, count FROM capsules WHERE line = ? AND lower(family) = lower(?)"
        " AND count > 0 ORDER BY name", (line, fam)
    ).fetchall()
    if len(rows) == 1:
        delta = dec(conn, rows[0]["id"])
        log_brew(conn, rows[0]["id"], fam, source, delta=delta)
        conn.commit()
        return {"action": "decremented", "family": fam, "capsule": rows[0]["name"]}
    log_brew(conn, None, fam, source)
    conn.commit()
    if not rows:
        in_stock = conn.execute(
            "SELECT COUNT(*) FROM capsules WHERE line = ? AND lower(family) = lower(?)", (line, fam)
        ).fetchone()[0]
        return {"action": "unknown" if not in_stock else "out-of-stock", "family": fam}
    return {"action": "pending", "family": fam, "candidates": [r["name"] for r in rows]}


def _queue_unknown(conn, line: str, source: str) -> dict:
    """A brew whose cup size we don't know (Original Line, or a family this line doesn't have).
    Queue it without a family: the owner picks from everything in stock on that line."""
    rows = conn.execute(
        "SELECT name FROM capsules WHERE line = ? AND count > 0 ORDER BY name", (line,)
    ).fetchall()
    if not rows:
        return {"action": "unknown", "family": None}
    log_brew(conn, None, None, source, line=line)
    conn.commit()
    return {"action": "pending", "family": None, "candidates": [r["name"] for r in rows]}


def resolve_pending(conn, capsule_id: int, brew_id: int | None = None) -> dict:
    capsule = conn.execute("SELECT id, name, family, line FROM capsules WHERE id = ?",
                           (capsule_id,)).fetchone()
    if capsule is None:
        raise ValueError("capsule not found")
    if brew_id is None:
        # prefer a pending of the capsule's own family; a familyless pending (the Original Line
        # reads no barcode) is still a fair answer, but another cup size's is not
        pend = conn.execute(
            "SELECT id FROM brews WHERE capsule_id IS NULL AND delta < 0"
            " AND (family IS NULL OR lower(family) = lower(?))"
            " AND (line = ? OR line = '') ORDER BY (family IS NULL), id LIMIT 1",
            (capsule["family"], capsule["line"]),
        ).fetchone()
        brew_id = pend["id"] if pend else None
    else:
        # a client-supplied id must point at a genuinely pending brew — resolving an
        # already-assigned one would double-decrement the capsule
        pend = conn.execute("SELECT capsule_id, delta, line FROM brews WHERE id = ?",
                            (brew_id,)).fetchone()
        if pend is None or pend["capsule_id"] is not None or pend["delta"] >= 0:
            raise ValueError("not a pending brew")
        if pend["line"] and pend["line"] != capsule["line"]:
            raise ValueError("pending brew belongs to the other capsule system")
    if brew_id is None:
        raise ValueError("no pending brew")
    # claim the row in the statement that tests it: two taps must not both decrement
    claimed = conn.execute(
        "UPDATE brews SET capsule_id = ? WHERE id = ? AND capsule_id IS NULL AND delta < 0",
        (capsule_id, brew_id),
    ).rowcount
    if not claimed:
        raise ValueError("not a pending brew")
    # the capsule may already be empty (the pending exists because stock ran out): store what
    # its count actually changed by, so undoing the resolved brew cannot credit phantom stock
    delta = dec(conn, capsule_id)
    conn.execute("UPDATE brews SET delta = ? WHERE id = ?", (delta, brew_id))
    conn.commit()
    return {"action": "resolved", "capsule": capsule["name"]}


def dismiss_pending(conn, brew_id: int) -> dict:
    # delta < 0: a maintenance event is also capsule-less, and dismissing one would erase
    # the last-cleaned record (maintenance_state would report it never done).
    conn.execute("DELETE FROM brews WHERE id = ? AND capsule_id IS NULL AND delta < 0", (brew_id,))
    conn.commit()
    return {"action": "dismissed"}


def undo_brew(conn, brew_id: int) -> dict:
    """Reverse a logged brew/restock and remove it from history."""
    row = conn.execute("SELECT capsule_id, delta FROM brews WHERE id = ?", (brew_id,)).fetchone()
    if row is None:
        raise ValueError("brew not found")
    if row["capsule_id"] is None and row["delta"] == 0:
        raise ValueError("a maintenance event is not a brew; it cannot be undone")
    # delete first, conditional on the values just read: a double tap must not reverse twice,
    # and a reassign that committed meanwhile changes both columns, so this refuses it too
    if not conn.execute("DELETE FROM brews WHERE id = ? AND capsule_id IS ? AND delta = ?",
                        (brew_id, row["capsule_id"], row["delta"])).rowcount:
        raise ValueError("brew changed meanwhile")
    if row["capsule_id"] is not None:
        dec(conn, row["capsule_id"], -row["delta"])
    conn.commit()
    return {"action": "undone"}


def set_brew_capsule(conn, brew_id: int, capsule_id: int) -> dict:
    """Reassign (or resolve) a brew to a different capsule, fixing the counts. The stored
    delta is the change actually applied to the capsule the brew now points at, so undoing it
    never credits stock that was clamped away when the target was already empty. A delta-0
    brew (never charged anywhere) charges the target a full unit when it is moved on."""
    row = conn.execute("SELECT capsule_id, delta, source, line FROM brews WHERE id = ?",
                       (brew_id,)).fetchone()
    target = conn.execute("SELECT family, line FROM capsules WHERE id = ?",
                          (capsule_id,)).fetchone()
    if row is None:
        raise ValueError("brew not found")
    if target is None:
        raise ValueError("capsule not found")
    # same boundary as resolve_pending: one brew cannot move to the other capsule system
    if row["line"] and row["line"] != target["line"]:
        raise ValueError("brew belongs to the other capsule system")
    # a restock and a maintenance event are not brews; a 0-delta brew stays moveable so a
    # mis-attributed one can still be corrected
    if row["delta"] > 0 or row["source"] in MAINTENANCE:
        raise ValueError("only brews can be reassigned")
    # claim the row before moving stock: a second request (double tap) must not apply the
    # same move again; the value read above is what this plan was based on
    claimed = conn.execute(
        "UPDATE brews SET capsule_id = ?, family = ? WHERE id = ? AND capsule_id IS ? AND delta = ?",
        (capsule_id, target["family"], brew_id, row["capsule_id"], row["delta"]),
    ).rowcount
    if not claimed:
        raise ValueError("brew changed meanwhile")
    delta = row["delta"]
    if row["capsule_id"] is not None and row["capsule_id"] != capsule_id:
        dec(conn, row["capsule_id"], -delta)  # give the unit back where it came from
    if row["capsule_id"] != capsule_id:
        # the target may be empty, in which case nothing leaves it; keep that applied delta
        # so moving the brew back later cannot credit stock that was never consumed. A 0-delta
        # brew was never charged anywhere (it was logged against an empty capsule), so charge
        # the target now: the reassignment must actually move the brew's unit.
        delta = dec(conn, capsule_id, row["delta"] or -1)
        conn.execute("UPDATE brews SET delta = ? WHERE id = ?", (delta, brew_id))
    conn.commit()
    return {"action": "reassigned"}


def delete_capsule(conn, capsule_id: int) -> dict:
    """Deleting a capsule that has brew history would orphan those rows: the activity list
    loses the name and the spend KPI the price. Same rule as the stock-take — a capsule you
    have used is retired by setting its count to 0."""
    if not conn.execute("SELECT 1 FROM capsules WHERE id = ?", (capsule_id,)).fetchone():
        raise ValueError("capsule not found")
    if conn.execute("SELECT 1 FROM brews WHERE capsule_id = ? LIMIT 1", (capsule_id,)).fetchone():
        raise ValueError("capsule has brew history: set its count to 0 instead of deleting it")
    conn.execute("DELETE FROM capsules WHERE id = ?", (capsule_id,))
    conn.commit()
    return {"ok": True}


def brew_stats(conn) -> dict:
    """Raw consumption events for the client to aggregate (timezone-local), scoped to the
    machine's line — the other line's history must not feed this machine's days-left or
    average. A brew that never named a capsule (unknown brew) counts for the line it was
    logged on (rows from before that column still count for the line in use); one orphaned
    by a pre-2026 deletion has no line at all and stays out."""
    line = machine_line(conn)
    rows = conn.execute(
        """SELECT b.ts, b.capsule_id, b.delta FROM brews b
           LEFT JOIN capsules c ON c.id = b.capsule_id
           WHERE c.line = ? OR (b.capsule_id IS NULL AND (b.line = ? OR b.line = ''))
           ORDER BY b.id DESC LIMIT 5000""", (line, line))
    return {"brews": [dict(r) for r in rows]}


# ------------------------------------------------------------------- identification

def hex_to_rgb(value: str) -> tuple[int, int, int]:
    value = str(value or "").lstrip("#")
    if len(value) == 3:
        value = "".join(ch * 2 for ch in value)
    try:
        return tuple(int(value[i:i + 2], 16) for i in (0, 2, 4))  # type: ignore[return-value]
    except ValueError:
        return (128, 128, 128)


def color_distance(a: str, b: str) -> float:
    """Redmean colour distance — cheap and better than plain RGB for skin/coffee tones."""
    r1, g1, b1 = hex_to_rgb(a)
    r2, g2, b2 = hex_to_rgb(b)
    rbar = (r1 + r2) / 2
    dr, dg, db = r1 - r2, g1 - g2, b1 - b2
    return ((2 + rbar / 256) * dr * dr + 4 * dg * dg + (2 + (255 - rbar) / 256) * db * db) ** 0.5


def rank_by_color(conn, color: str, limit: int = 8, line: str | None = None) -> list[dict]:
    """Closest capsule colours first. `line` (the machine's capsule system) keeps a Vertuo pod
    out of an Original Line shortlist; None ranks across every line."""
    rows = [dict(r) for r in conn.execute(
        "SELECT id, name, family, color, image, count FROM capsules"
        + (" WHERE line = ?" if line else ""), (line,) if line else ()
    )]
    for row in rows:
        row["distance"] = round(color_distance(color, row["color"]))
    rows.sort(key=lambda r: r["distance"])
    return rows[:limit]


def capsule_names_in(conn, text: str, rows=None, line: str | None = None) -> list[dict]:
    """Capsules whose full name is readable in a transcription, longest name first. A partial
    read matches nothing — 'DOUBLE ESPRESSO' fits three flavours, 'DOUBLE ESPRESSO CHIARO' one.
    Tokens count wherever they appear, since a pod prints its name around the base twice and a
    transcription happily reads them out of order. Matching the transcription (not the model's
    answer) is what stops a shortlisted name being handed back as a 'read'. Pass `rows` to match
    against the catalogue instead of the inventory, `line` to stay in one capsule system."""
    words = set(re.findall(r"[a-z0-9]+", (text or "").lower()))
    if rows is None:
        rows = [dict(r) for r in conn.execute(
            "SELECT id, name, family, color, image, count FROM capsules"
            + (" WHERE line = ?" if line else ""), (line,) if line else ())]
    hits = []
    for row in rows:
        tokens = set(re.findall(r"[a-z0-9]+", row["name"].lower()))
        if tokens and tokens <= words:
            hits.append(row)
    hits.sort(key=lambda r: -len(r["name"]))
    # Two equally specific names (e.g. a box listing several capsules) is not an identification.
    if len(hits) > 1 and len(hits[0]["name"]) == len(hits[1]["name"]):
        return []
    if hits or not words:
        return hits
    # No full name, but a one-word misread still resolves ('VOLTESO' → Voltesso) — only when
    # every resolvable word points at the same capsule, and never on a cup-size word.
    found = {}
    for word in words - FAMILY_WORDS:
        r = match_capsule(conn, word, line)
        if r:
            found[r["id"]] = r
    return list(found.values()) if len(found) == 1 else []


def match_capsule(conn, name: str, line: str | None = None) -> dict | None:
    """Resolve a name read off a photo to a capsule. Small models misspell what they read and
    often only catch part of it ('CHIARO' for Double Espresso Chiaro), and a bottom-of-pod photo
    is silver, which shortlists the wrong capsules entirely — so match the printed name against
    the whole catalogue. `line` restricts the search to the machine's system, so a Vertuo name
    is never matched on an Original Line machine. ponytail: difflib + a unique-token rule, no
    fuzzy scoring of our own."""
    rows = [dict(r) for r in conn.execute(
        "SELECT id, name, family, color, image, count FROM capsules"
        + (" WHERE line = ?" if line else ""), (line,) if line else ()
    )]
    keys = {re.sub(r"[^a-z0-9]", "", r["name"].lower()): r for r in rows}
    names = {r["id"]: re.findall(r"[a-z0-9]+", r["name"].lower()) for r in rows}
    needle = re.sub(r"[^a-z0-9]", "", (name or "").lower())
    tokens = re.findall(r"[a-z0-9]+", (name or "").lower())
    if not tokens or set(tokens) <= FAMILY_WORDS:
        # a bare cup size ("espresso", "double espresso") names no capsule: every pod prints one
        return None
    if needle in keys:
        return keys[needle]
    # A partial read is only usable when exactly one name ends with it: 'CHIARO' → Double
    # Espresso Chiaro, while 'DOUBLE ESPRESSO' fits several flavours and stays a colour question.
    tails = [r for r in rows if names[r["id"]][-len(tokens):] == tokens]
    if len(tails) == 1:
        return tails[0]
    # Typo fallback ('VOLTESO'), refusing to guess when two names fit equally well.
    scored = sorted(((difflib.SequenceMatcher(None, needle, k).ratio(), k) for k in keys), reverse=True)
    if scored and scored[0][0] >= 0.8 and (len(scored) == 1 or scored[1][0] < scored[0][0]):
        return keys[scored[0][1]]
    return None


def _vision_content(req) -> str:
    with urllib.request.urlopen(req, timeout=120) as resp:
        content = json.load(resp)["choices"][0]["message"].get("content", "")
    return content if isinstance(content, str) else ""


def vision_pick(image_data_url: str, candidates: list[dict], line: str = DEFAULT_LINE,
                fetch=None) -> dict | None:
    """Ask an OpenAI-compatible vision model. Exact when the photo shows a printed name — on a
    capsule the name sits next to the cup size (Vertuo: around the aluminium base; Original: on
    the top foil) or on a sleeve/box. On a top-down photo of the bare dome it only refines colour."""
    if not (VISION_BASE_URL and VISION_MODEL) or not image_data_url:
        return None
    names = [c["name"] for c in candidates]
    prompt = (
        f"This is a photo of a Nespresso {LINE_LABELS[line]} capsule or its packaging. The "
        "capsule name is printed on the pod itself, next to the cup size, and on sleeves and "
        "boxes. Transcribe every word you can actually read into 'text' — never "
        "complete a word you cannot read, and never copy a word from the list below. Then set "
        "'name' to the capsule name exactly as it appears in 'text'; only if the image shows no "
        "legible text at all, set 'name' to the closest colour match from this list (name one): " + ", ".join(names) +
        '. Reply with compact JSON only, reason under 10 words: '
        '{"text": <transcribed text or empty>, "name": <name or null>, "reason": <short>}'
    )
    body = json.dumps({
        "model": VISION_MODEL, "reasoning_effort": "none", "temperature": 0, "max_tokens": 500,
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": image_data_url}},
        ]}],
    }).encode()
    req = urllib.request.Request(
        f"{VISION_BASE_URL}/chat/completions", data=body,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {VISION_API_KEY}"},
    )
    try:
        content = (fetch or _vision_content)(req)
    except Exception as err:  # noqa: BLE001 - vision is best-effort
        # the message can carry the backend host/port: keep it server-side (like /api/notify-test)
        print(f"vision backend unreachable: {err}", file=sys.stderr)
        return {"error": "vision backend unreachable"}
    if not isinstance(content, str):
        # an OpenAI-compatible backend may answer content:null (refusal, max_tokens) or a
        # parts list; the colour shortlist must survive that instead of a 400
        return {"error": "unparseable", "raw": ""}
    match = re.search(r"\{.*\}", content, re.S)
    if not match:
        return {"error": "unparseable", "raw": content[:200]}
    try:
        picked = json.loads(match.group(0))
    except json.JSONDecodeError:
        # Small models wrap JSON in fences and quote with single quotes. ponytail: swap the
        # JSON literals and hand it to literal_eval, rather than reach for a repair library.
        try:
            picked = ast.literal_eval(re.sub(
                r"\b(null|true|false)\b",
                lambda m: {"null": "None", "true": "True", "false": "False"}[m.group(1)],
                match.group(0)))
        except (ValueError, SyntaxError):
            return {"error": "unparseable", "raw": content[:200]}
    if not isinstance(picked, dict):
        return {"error": "unparseable", "raw": content[:200]}
    return {"name": picked.get("name"), "reason": picked.get("reason", ""),
            "text": picked.get("text", "")}


def identify(conn, color: str, image_data_url: str | None = None, line: str | None = None,
             fetch=None) -> dict:
    """Closest capsules to a photo. Everything here is scoped to the machine's capsule system:
    an Original Line machine must never be offered a Vertuo pod."""
    line = valid_line(line or machine_line(conn))
    candidates = rank_by_color(conn, color, line=line)
    result = {"color": color, "candidates": candidates, "vision": None,
              "vision_enabled": bool(VISION_BASE_URL and VISION_MODEL),
              "line": line}
    if image_data_url:
        # only data: images are forwarded — a client-supplied http(s) URL would make the
        # vision backend fetch whatever it points at (an SSRF primitive from its host)
        result["vision"] = vision_pick(image_data_url, candidates, line, fetch) \
            if image_data_url.startswith("data:image/") else None
    vis = result["vision"]
    if vis and not vis.get("error"):
        # a small model can answer with a list or number where a string belongs: coerce, or
        # the handler dies with AttributeError instead of saying "no match"
        text = vis.get("text") if isinstance(vis.get("text"), str) else ""
        text = text.strip()
        hits = capsule_names_in(conn, text, line=line) if text else []
        if hits:  # a name read off the pod outranks the colour shortlist
            vis["name"] = hits[0]["name"]
            result["candidates"] = [hits[0]] + [c for c in candidates if c["id"] != hits[0]["id"]]
        elif text:
            # Legible, but no capsule by that name is in the inventory. If the catalogue knows it,
            # say so — the add dialog can prefill it from there — rather than fall back to colour.
            cat = capsule_names_in(conn, text, rows=[c for c in known_catalogue()
                                                     if entry_line(c) == line])
            vis["name"] = cat[0]["name"] if cat else None
            vis["not_owned"] = bool(cat)
        elif isinstance(vis.get("name"), str):
            # No text at all: the model's colour opinion is worth less than the colour ranking
            # the browser already did, so report it without reordering the candidates.
            hit = match_capsule(conn, vis["name"], line)
            if hit:
                vis["name"] = hit["name"]
    return result


def set_capsule_order(conn, ids: list[int]) -> None:
    """Save the drag order for the machine's line. The stored list is shared by both lines,
    so the other line's ids are kept in their existing order instead of being dropped."""
    line = machine_line(conn)
    keep_ids = {str(r["id"]) for r in conn.execute(
        "SELECT id FROM capsules WHERE line != ?", (line,))}
    new = [str(int(i)) for i in ids]
    # other-line ids stay, in the order they already had; stale ids are dropped
    keep = [x for x in get_setting(conn, "capsule_order").split(",") if x in keep_ids]
    conn.execute(
        "INSERT OR REPLACE INTO settings VALUES ('capsule_order', ?)",
        (",".join(new + [x for x in keep if x not in set(new)]),),
    )
    conn.commit()


def save_setup(conn: sqlite3.Connection, counts: dict) -> dict:
    """First-run stock-take: apply the counts the owner entered and drop the seed rows they
    left at 0 (a row with brew history is kept). Ids not sent are left untouched."""
    if not isinstance(counts, dict) or not counts:
        raise ValueError("counts must be a non-empty object")
    line = machine_line(conn)
    own = {r["id"] for r in conn.execute("SELECT id FROM capsules WHERE line = ?", (line,))}
    updated = removed = 0
    for key, value in counts.items():
        try:
            cid, count = int(key), max(0, int(value or 0))
        except (TypeError, ValueError):
            continue
        if cid not in own:
            continue  # the dialog only lists the machine's own line
        conn.execute("UPDATE capsules SET count = ? WHERE id = ?", (count, cid))
        updated += 1
        if count == 0 and not conn.execute(
            "SELECT 1 FROM brews WHERE capsule_id = ? LIMIT 1", (cid,)
        ).fetchone():
            conn.execute("DELETE FROM capsules WHERE id = ?", (cid,))
            removed += 1
    # The other line's seed rows are never in `counts`, so they would stay behind at count 0 —
    # "owned" (hidden from the known picker) and shown as empty tiles after a line switch.
    # An unused one has nothing to keep; stock or brew history on the other line stays.
    for r in conn.execute("SELECT id FROM capsules WHERE line != ? AND count = 0", (line,)):
        if not conn.execute("SELECT 1 FROM brews WHERE capsule_id = ? LIMIT 1", (r["id"],)).fetchone():
            conn.execute("DELETE FROM capsules WHERE id = ?", (r["id"],))
            removed += 1
    conn.execute("INSERT OR REPLACE INTO settings VALUES ('setup_done', '1')")
    conn.commit()
    return {"ok": True, "updated": updated, "removed": removed}


def log_maintenance(conn, task: str) -> dict:
    """Record a cleaning/descaling. Logged as an event (delta 0) so it shows in activity."""
    if task not in MAINTENANCE:
        raise ValueError("unknown maintenance task")
    log_brew(conn, None, None, task, delta=0)
    conn.commit()
    return {"action": "logged", "task": task}


def interval_days(conn, task: str, default: int) -> int:
    """Configured interval for a task, falling back to the default if unset or invalid."""
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (task + "_days",)).fetchone()
    if not row:
        return default
    try:
        n = int(row["value"])
    except (TypeError, ValueError):
        return default
    return min(n, 36500) if n > 0 else default  # a huge value would overflow timedelta()


def maintenance_state(conn) -> list[dict]:
    """Last-done / next-due for each recurring upkeep task."""
    now = datetime.now(timezone.utc)
    out = []
    for task, (label, default_days) in MAINTENANCE.items():
        days = interval_days(conn, task, default_days)
        row = conn.execute(
            "SELECT ts FROM brews WHERE source = ? AND capsule_id IS NULL AND delta = 0"
            " ORDER BY id DESC LIMIT 1", (task,)
        ).fetchone()
        last = row["ts"] if row else None
        try:
            nxt = datetime.fromisoformat(last) if last else None
            if nxt and nxt.tzinfo is None:  # a foreign/hand-edited backup may omit the offset
                nxt = nxt.replace(tzinfo=timezone.utc)
            if nxt:
                nxt += timedelta(days=days)
        except (TypeError, ValueError):  # a hand-edited backup must not brick /api/state
            last = nxt = None
        out.append({
            "task": task, "label": label, "every_days": days, "last": last,
            "next": nxt.isoformat(timespec="seconds") if nxt else None,
            "due": nxt is None or now >= nxt,
        })
    return out


# ------------------------------------------------------------------ notifications

def get_setting(conn: sqlite3.Connection, key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A stored topic URL must not bounce the server to an arbitrary host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_ntfy_opener = urllib.request.build_opener(_NoRedirect())


def ntfy_host_ok(url: str) -> None:
    """A client-chosen test target must stay on an ntfy host. Without this, a client
    could make the server POST to arbitrary LAN hosts — a server-driven port scan."""
    p = urlparse(url)
    host = (p.hostname or "").lower()
    if p.scheme == "https" and (host == "ntfy.sh" or host.endswith(".ntfy.sh")):
        return
    if host in ("localhost", "127.0.0.1"):
        return
    raise ValueError("test target must be ntfy.sh or localhost")


def ntfy_url_ok(url: str) -> str:
    """A *stored* topic URL must be plain http(s) without credentials. A file:/ or other scheme
    makes the server read a local path on every state change, and `user:pass@` would put a
    password into the push. Private hosts stay allowed on purpose — a self-hosted ntfy on the
    LAN is the normal case, and the owner configures this, unlike a client-chosen test target."""
    p = urlparse((url or "").strip())
    # Non-ASCII cannot go into a request line (urllib fails), and the masked value /api/state
    # hands out must never be saved back as a "topic" — an old cached page would do that.
    if not url.isascii() or any(c.isspace() for c in url):
        raise ValueError("notify URL must be an http(s) topic URL")
    if p.scheme not in ("http", "https") or not p.hostname or p.username or p.password:
        raise ValueError("notify URL must be an http(s) topic URL")
    return url.strip()


def mask_ntfy(url: str) -> str:
    """What /api/state hands out: the host is enough to recognise the topic, the topic itself
    is a bearer secret — anyone who knows it can publish to the owner's phone (and read the
    pushes). /api/export keeps the real URL, a backup has to restore."""
    p = urlparse(url or "")
    if not p.scheme or not p.netloc:
        return ""
    return f"{p.scheme}://{p.netloc}/•••" if p.path.strip("/") else f"{p.scheme}://{p.netloc}"


def ntfy_send(url: str, message: str, title: str = "Nespresso") -> str | None:
    """POST to an ntfy topic (ntfy.sh or self-hosted). Returns an error string, or None."""
    if urlparse(url).scheme not in ("http", "https"):
        return "notify target must be http(s)"  # never let a stored URL read a local file
    try:
        with _ntfy_opener.open(
            urllib.request.Request(url, data=message.encode(), headers={"Title": title}),
            timeout=10,
        ):
            return None
    except Exception as err:  # noqa: BLE001 - notifications are best-effort
        return str(err)


def notify_check(conn: sqlite3.Connection, send=None) -> None:
    """After any state change: push one reminder per capsule that just ran low and per
    overdue upkeep task — at most once per episode; restocking or logging the task arms
    the next one. A queued brew is announced once per pending row. Messages are English
    (the server doesn't know the reader's UI language).
    ponytail: episodes are tracked in settings keys, not a new table."""
    url = get_setting(conn, "ntfy_url")
    if not url:
        return  # unconfigured: don't record episodes either, so configuring it later
    send = send or ntfy_send    # immediately reports what is low / due right now
    messages: list[tuple[str, str]] = []
    # Only the machine's own line can run low for its owner; the other line is not in use.
    line = machine_line(conn)
    low = {r["id"] for r in conn.execute(
        "SELECT id FROM capsules WHERE count <= threshold AND line = ?", (line,))}
    # Episodes are per line: a line switch must not re-announce what was already pushed.
    notified = {int(x) for x in get_setting(conn, f"notified_low_{line}").split(",") if x.isdigit()}
    for cid in sorted(low - notified):
        r = conn.execute("SELECT name, count FROM capsules WHERE id = ?", (cid,)).fetchone()
        if r:  # a failed send still marks the episode done — a retry storm is worse
            messages.append((f"{r['name']}: only {r['count']} left",
                             "Nespresso - running low"))
    conn.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)",
                 (f"notified_low_{line}", ",".join(str(i) for i in sorted(low)),))
    # A brew the detector could not pin to a capsule waits in the dashboard for a pick. Only
    # announce one the dashboard can actually offer a capsule for — an out-of-stock or unknown
    # brew has nothing to choose, so "which capsule?" would be a dead end.
    pending = conn.execute(
        """SELECT b.id, b.family, b.source,
                  (SELECT COUNT(*) FROM capsules c
                    WHERE c.line = ? AND c.count > 0
                      AND (b.family IS NULL OR lower(c.family) = lower(b.family))) AS picks
           FROM brews b WHERE b.capsule_id IS NULL AND b.delta < 0
             AND (b.line = ? OR b.line = '') ORDER BY b.id""",
        (line, line)).fetchall()
    announced = {int(x) for x in get_setting(conn, "notified_pending").split(",") if x.isdigit()}
    # Pruned against every pending row, not just this line's: a line switch must not
    # forget an announcement and repeat it when the owner switches back.
    still_pending = {r["id"] for r in conn.execute(
        "SELECT id FROM brews WHERE capsule_id IS NULL AND delta < 0")}
    for p in pending:
        if p["id"] in announced or not p["picks"]:
            continue  # already said, or no capsule to pick — a restock will make it one later
        announced.add(p["id"])
        what = f"{p['family']} brew" if p["family"] else "brew"
        messages.append((f"{what} from {p['source']} needs a capsule - open the dashboard to pick it",
                         "Nespresso - which capsule?"))
    conn.execute("INSERT OR REPLACE INTO settings VALUES ('notified_pending', ?)",
                 (",".join(str(i) for i in sorted(announced & still_pending)),))
    due = [m for m in maintenance_state(conn) if m["due"]]
    notified_m = {x for x in get_setting(conn, "notified_maint").split(",") if x}
    for m in due:
        if m["task"] not in notified_m:
            messages.append((f"{m['label']} is due (every {m['every_days']} days)",
                             "Nespresso - upkeep due"))
    conn.execute("INSERT OR REPLACE INTO settings VALUES ('notified_maint', ?)",
                 (",".join(sorted(m["task"] for m in due)),))
    # Commit before sending: a stalled ntfy host must not hold the write lock a concurrent
    # brew (the machine integration) waits for.
    conn.commit()
    for message, title in messages:
        err = send(url, message, title=title)
        if err:
            print(f"notify failed: {err}", file=sys.stderr)


def _capsule_key(c: dict) -> str:
    """Identity for the new-capsule episode list: sku, or the name for a sku-less entry."""
    return (c.get("sku") or "").strip() or "name:" + (c.get("name") or "").strip().lower()


def _parse_keys(stored: str) -> set[str]:
    """`notified_new` is stored as a JSON list: a capsule name may contain a comma, which the
    old comma-joined form splits into keys that never match (a re-push on every pull)."""
    try:
        return set(json.loads(stored))
    except ValueError:
        return {x for x in stored.split(",") if x}  # installs written before the JSON form


def notify_new_capsules(conn, entries: list[dict] | None = None, send=None) -> None:
    """One push when a scanner pull turned up capsules the owner does not have yet, on the
    machine's line (same rule as the dashboard's banner — and one push total, the banner
    lists them all on the next visit). Announced identities live in `notified_new`, never
    pruned: a delisted capsule must not re-announce when the store relists it. The very
    first check silently takes the whole current diff as read — an upgraded install must
    not announce the entire store; only things from then on are new."""
    remote = remote_entries() if entries is None else entries
    line = machine_line(conn)
    stored = get_setting(conn, "notified_new", None)
    if stored is None:
        # Every line is baselined: a later machine-line switch must not announce the backlog
        # of the other line (the banner already shows it, and README promises "whole store").
        baseline = {_capsule_key(c) for ln in FAMILIES for c in new_for_line(conn, ln, remote)}
        conn.execute("INSERT OR REPLACE INTO settings VALUES ('notified_new', ?)",
                     (json.dumps(sorted(baseline)),))
        conn.commit()
        return
    keyed = {_capsule_key(c): c for c in new_for_line(conn, line, remote)}
    announced = _parse_keys(stored)
    todo = [k for k in keyed if k not in announced]
    if not todo:
        return
    url = get_setting(conn, "ntfy_url")
    if todo and url:
        send = send or ntfy_send
        names = [keyed[k]["name"] or keyed[k]["sku"] for k in todo]
        msg = f"New {LINE_LABELS[line]} capsules in the store: " + ", ".join(names[:4])
        if len(names) > 4:
            msg += f" …and {len(names) - 4} more"
        err = send(url, msg, title="Nespresso - new capsules")
        if err:
            # same as the other episodes: a retry storm is worse — the dashboard's
            # banner still shows them
            print(f"notify failed: {err}", file=sys.stderr)
    conn.execute("INSERT OR REPLACE INTO settings VALUES ('notified_new', ?)",
                 (json.dumps(sorted(announced | set(todo))),))
    conn.commit()


_notify_lock = threading.Lock()


def notify_async() -> None:
    """Run notify_check off the request path (own connection — sqlite3 connections are
    bound to the thread that opened them). Serialized: concurrent state changes fire
    overlapping checks, and without the lock each would read the same not-yet-notified
    set and send duplicates."""
    def run():
        with _notify_lock:
            try:
                notify_check(connect())
            except Exception as err:  # noqa: BLE001 - one bad settings row must not
                print(f"notify failed: {err}", file=sys.stderr)  # kill every future check
    threading.Thread(target=run, daemon=True).start()


# ---------------------------------------------------------------------- backup

def export_data(conn: sqlite3.Connection) -> dict:
    """Full dump of every table, ready to POST back to /api/import."""
    return {
        "format": "nespresso-stats-backup", "version": 1, "exported": now_iso(),
        "capsules": [dict(r) for r in conn.execute("SELECT * FROM capsules ORDER BY id")],
        "brews": [dict(r) for r in conn.execute("SELECT * FROM brews ORDER BY id")],
        "settings": [dict(r) for r in conn.execute("SELECT * FROM settings ORDER BY key")],
    }


def import_data(conn: sqlite3.Connection, data: dict) -> dict:
    """Replace all data with a /api/export backup. Deletes run only after the payload
    shape is validated; a failure mid-import rolls the transaction back, so a malformed
    upload can't half-wipe the db. Only real schema columns are inserted (values stay
    parameterized), so a hostile file can't reach SQL itself."""
    if data.get("format") not in (None, "nespresso-stats-backup"):
        raise ValueError("not a nespresso-stats backup")
    for table in ("capsules", "brews", "settings"):
        if not isinstance(data.get(table), list):
            raise ValueError(f"not a backup: missing '{table}'")
    try:
        for table in ("capsules", "brews", "settings"):
            valid = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            conn.execute(f"DELETE FROM {table}")
            for row in data[table]:
                if not isinstance(row, dict):  # a string row would raise AttributeError below
                    raise ValueError(f"bad row in '{table}'")
                cols = {k: v for k, v in row.items() if k in valid}
                # same validation a fresh /api/settings write would apply — a restored file
                # must not smuggle in a file:/ or credential-bearing notify URL
                if table == "settings" and row.get("key") == "ntfy_url" and row.get("value"):
                    ntfy_url_ok(str(row["value"]))
                if not cols:
                    raise ValueError(f"empty row in '{table}'")
                conn.execute(
                    f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join(':' + k for k in cols)})",
                    cols,
                )
        # An imported backup is an existing install — never ask it to run the first-run wizard.
        if not conn.execute("SELECT 1 FROM settings WHERE key='setup_done'").fetchone():
            conn.execute("INSERT INTO settings VALUES ('setup_done', '1')")
        repair_nonfinite(conn)  # a row value can be a string SQLite turns into inf
        # an older backup carries no skus: stamp them (and the renames), but never commit here —
        # the restore's rollback must still undo everything on a later failure
        backfill_skus(conn, commit=False)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {"ok": True, "capsules": conn.execute("SELECT COUNT(*) FROM capsules").fetchone()[0],
            "brews": conn.execute("SELECT COUNT(*) FROM brews").fetchone()[0]}


def available_languages() -> list[dict]:
    """Discover UI translations under static/i18n. Each file names itself via `language`,
    so a contributor adds one JSON file and nothing else."""
    out = []
    for path in sorted((ROOT / "static" / "i18n").glob("*.json")):
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            continue
        out.append({
            "code": path.stem,
            "label": data.get("language", path.stem),
            "flag": data.get("flag", ""),
        })
    out.sort(key=lambda x: x["code"] != "en")  # English first, then alphabetical
    return out


# ------------------------------------------------------------- scanner catalogue
# nespresso-scanner (own repo) rescans the store twice a day and publishes the
# machine-readable capsule catalogue. Its diff against capsules.json is the
# "new capsule" hint. CATALOGUE_URL empty disables the whole thing.
SCANNER_URL = os.environ.get(
    "CATALOGUE_URL",
    "https://raw.githubusercontent.com/avpnusr/nespresso-scanner/main/catalogue.json",
)
_scanner_entries: list[dict] = []  # last good remote entries; empty until the first fetch
_scanner_lock = threading.Lock()


def remote_entries() -> list[dict]:
    with _scanner_lock:
        return list(_scanner_entries)


def sanitise_entries(data) -> list[dict]:
    """Remote entries we can use. The catalogue is scraped JSON, so a field of the wrong type
    ({"sku": 5}) must not reach merge_catalogue and take /api/state down with it."""
    if not isinstance(data, dict):
        return []
    out = []
    for e in data.get("capsules") or []:
        if not isinstance(e, dict):
            continue
        sku = e["sku"] if isinstance(e.get("sku"), str) else ""
        name = e["name"] if isinstance(e.get("name"), str) else ""
        # a non-string line is unhashable in valid_line's `in FAMILIES`; the entry stays
        # usable with the default line if the field is junk
        line = e["line"] if isinstance(e.get("line"), str) else ""
        if sku or name:
            out.append({**e, "sku": sku, "name": name, "line": line})
    return out


def refresh_scanner() -> list[dict]:
    """Fetch the remote catalogue once. Keeps the last good data on failure and never
    raises — a dead host must not break the dashboard."""
    if not SCANNER_URL:
        return []
    try:
        with urllib.request.urlopen(SCANNER_URL, timeout=10) as resp:
            # capped: a hostile or broken catalogue host must not be able to grow this process
            good = sanitise_entries(json.loads(resp.read(2 * 1024 * 1024),
                                               parse_constant=_reject_constant,
                                               parse_float=_finite_float))
        if good:  # a malformed or empty payload keeps the last good pull
            with _scanner_lock:
                _scanner_entries[:] = good
    except Exception as err:  # noqa: BLE001 - the remote catalogue is best-effort
        print(f"scanner catalogue: {err}", file=sys.stderr)
    return remote_entries()


def scanner_daemon() -> None:
    """Refresh at startup and every 6 h (the scanner publishes twice a day). Runs off
    the request path so /api/state is never blocked on the network. A pull that turned
    up genuinely new capsules for the machine's line triggers the ntfy push."""
    tick = threading.Event()
    while True:
        refresh_scanner()
        if remote_entries():
            try:
                notify_new_capsules(connect())  # own connection: different thread
            except Exception as err:  # noqa: BLE001 - notifications are best-effort
                print(f"notify failed: {err}", file=sys.stderr)
        tick.wait(6 * 3600)


def merge_catalogue(local: list[dict], remote: list[dict]) -> tuple[list[dict], list[dict]]:
    """Picker entries (local capsules.json + remote) and the remote diff ("new capsules").
    Diffs by sku first, name second — the store renames capsules, so a name-only diff
    would flag capsules already known as new. Remote entries are normalised (line,
    family) so the picker works with them."""
    local_skus = {(e.get("sku") or "").strip() for e in local}
    # line-scoped: both systems share names (Colombia), so a plain name match would hide one
    # line's capsule behind the other's
    local_names = {(entry_line(e), (e.get("name") or "").strip().lower()) for e in local}
    new: list[dict] = []
    seen: set[str] = set()
    for e in remote:
        if e.get("available") is False:
            continue  # the store delisted it — not a new capsule
        sku = (e.get("sku") or "").strip()
        name = (e.get("name") or "").strip().lower()
        if not name and not sku:
            continue
        line = valid_line(e.get("line"))
        if (sku and sku in seen) or (line, name) in local_names or (sku and sku in local_skus) \
                or (name and f"{line}:{name}" in seen):
            continue  # already known locally, or a duplicate inside the remote list
        seen.update(x for x in (sku, f"{line}:{name}" if name else "") if x)
        new.append({**e, "sku": sku, "line": line, "family": normalize_family(e.get("family"), line)})
    return [*local, *new], new


def local_catalogue() -> list[dict]:
    try:
        return json.loads(CATALOG.read_text())
    except (OSError, ValueError):
        return []


def known_catalogue() -> list[dict]:
    """Catalogue entries (name, family, colour, photo, intensity) — the capsules the app
    knows about: the local file plus the scanner's remote entries. Read per call so
    edits to capsules.json land without a restart.
    ponytail: no cache, the file is a few kB and /api/state is not hot."""
    return merge_catalogue(local_catalogue(), remote_entries())[0]


def owned_identity(conn) -> tuple[set[str], set[tuple[str, str]]]:
    """What the owner already has: sku first, (line, name) second. The one ownership rule the
    tile list and the new-capsule banner must agree on."""
    skus = {r["sku"] for r in conn.execute("SELECT sku FROM capsules") if r["sku"]}
    # keyed by line: owning Vertuo Colombia must not hide Original Colombia
    names = {(r["line"], r["name"].strip().lower())
             for r in conn.execute("SELECT name, line FROM capsules")}
    return skus, names


def new_for_line(conn, line: str, entries: list[dict] | None = None) -> list[dict]:
    """Remote-only catalogue entries the owner does not have yet (line-scoped) — the
    dashboard's "new capsules" banner and, on a scanner pull, the ntfy push. Ownership is
    sku when both sides have one, the name otherwise (same rule as picked `known`)."""
    remote = remote_entries() if entries is None else entries
    owned_skus, owned_names = owned_identity(conn)
    _, new = merge_catalogue(local_catalogue(), remote)
    return [c for c in new if entry_line(c) == line
            and not ((c.get("sku") or "").strip() in owned_skus
                     or (line, (c.get("name") or "").strip().lower()) in owned_names)]


def current_state(conn) -> dict:
    machine = {r["key"]: r["value"] for r in conn.execute("SELECT * FROM settings")}
    machine["ntfy_url"] = mask_ntfy(machine.get("ntfy_url", ""))  # topic stays server-side
    # One machine at a time: only the configured line's capsules are the dashboard's business.
    # Capsules of the other line stay in the db (switching back brings them right back).
    line = valid_line(machine.get("machine_line"))
    capsules = [dict(r) for r in conn.execute("SELECT * FROM capsules WHERE line = ?", (line,))]
    # Known-but-not-inventoried capsules of this line, for the "add capsule" picker.
    # Ownership is the sku when both sides have one (the store renames capsules), the name
    # otherwise (a hand-added capsule has no sku). `known` is the catalogue you don't own yet.
    owned_skus, owned_names = owned_identity(conn)

    def owned(c: dict) -> bool:
        sku = (c.get("sku") or "").strip()
        return (bool(sku) and sku in owned_skus) \
            or (entry_line(c), c.get("name", "").strip().lower()) in owned_names

    merged, _ = merge_catalogue(local_catalogue(), remote_entries())
    known = [c for c in merged if entry_line(c) == line and not owned(c)]
    new_capsules = new_for_line(conn, line)
    # Price watch: what the store currently asks for a stocked capsule (sku match,
    # line-scoped). The card shows a badge when it moved away from the price the owner paid.
    store_prices = {}
    for e in remote_entries():
        sku = (e.get("sku") or "").strip()
        if not sku or entry_line(e) != line:
            continue
        if e.get("available") is False:
            # the scanner marks a row it could not confirm unavailable and keeps its last price;
            # that stale price must not become a "the store now charges X" badge
            continue
        try:
            p = float(e.get("price"))
        except (TypeError, ValueError, OverflowError):  # a huge int in the catalogue
            continue
        if p > 0 and math.isfinite(p):
            store_prices[sku] = p
    for c in capsules:
        try:
            paid = float(c["price"])  # import_data trusts column shape, not value shape
        except (TypeError, ValueError):
            continue
        store = store_prices.get((c["sku"] or "").strip())
        if paid > 0 and store and abs(store - paid) > 0.005:
            c["store_price"] = store
    # Manual drag order wins; anything unlisted (new capsule) keeps family/name order at the end.
    order = [int(x) for x in str(machine.get("capsule_order") or "").split(",") if x.isdigit()]
    pos = {cid: i for i, cid in enumerate(order)}
    capsules.sort(key=lambda c: (pos.get(c["id"], len(order)), c["family"], c["name"]))
    # Same line rule as brew_stats: the activity list feeds "change"/"undo", which must not
    # touch the other line's stock. capsule_id is needed to preselect the brew's capsule.
    # A brew orphaned by a pre-2026 capsule deletion has no line left — it stays visible on
    # both lines (like a legacy capsule-less row), because undo can still clear it.
    brews = [dict(r) for r in conn.execute(
        """SELECT b.id, b.capsule_id, b.ts, b.source, b.family, b.delta,
                  c.name AS capsule_name
           FROM brews b LEFT JOIN capsules c ON c.id = b.capsule_id
           WHERE c.line = ? OR (b.capsule_id IS NULL AND (b.line = ? OR b.line = ''))
                 OR (b.capsule_id IS NOT NULL AND c.id IS NULL)
           ORDER BY b.id DESC LIMIT 12""", (line, line)
    )]
    # only this line's pendings (a row from before the line column stays visible on both)
    pending = [dict(r) for r in conn.execute(
        "SELECT id, family, ts, source FROM brews WHERE capsule_id IS NULL AND delta < 0"
        " AND (line = ? OR line = '') ORDER BY id", (line,)
    )]
    return {
        "capsules": capsules, "brews": brews, "pending": pending,
        "maintenance": maintenance_state(conn), "new_capsules": new_capsules,
        "machine": machine, "families": FAMILIES[line], "known": known,
        "lines": [{"key": k, "label": v} for k, v in LINE_LABELS.items()],
    }


# --------------------------------------------------------------------------- http

def forwarded_host(header: str | None, peer: str) -> str:
    """The X-Forwarded-Host a proxy overwrote, or "" when the request did not come from a
    declared proxy. The header itself is not a secret — only the peer address separates the
    proxy's value from a client forgery — and the last hop is the one a proxy appends."""
    try:
        addr = ipaddress.ip_address(peer)
    except ValueError:
        return ""
    if not any(addr in net for net in TRUSTED_PROXIES):
        return ""
    return (header or "").split(",")[-1].strip()


def origin_allowed(origin: str | None, host: str | None, forwarded_host: str | None = "") -> bool:
    """A browser always sends Origin on a mutating request, so a cross-site one is refused
    here — otherwise any page the owner visits could POST /api/import and wipe the db.
    Non-browser callers (the deck plugin, curl) send none and are not the threat model.
    X-Forwarded-Host covers a proxy that rewrites Host."""
    if not origin:
        return True
    return urlparse(origin).netloc.lower() in {h.lower() for h in (host, forwarded_host) if h}


def host_allowed(host: str | None, forwarded: str | None = "") -> bool:
    """Which Host a request may claim, checked on every /api route. The Origin guard
    compares against the request's *own* Host header — exactly what a DNS-rebinding page
    can make match: an attacker's domain, resolved by the attacker's own DNS to this
    machine. The browser keeps the attacker name, so *names* are not trusted here.
    Accepted are hosts browsed by IP address (direct LAN use, the container healthcheck),
    localhost, and the configured PUBLIC_HOST (a *named* deployment behind a proxy — set
    it for the public hostname, a .local/mDNS name, or any other alias).
    X-Forwarded-Host covers a Host-rewriting proxy, but forwarded_host() only lets a
    declared proxy (TRUST_PROXY) set it."""
    real = ((forwarded or "").split(",")[0].strip() or (host or "").strip())
    hostname = real.lower()
    if hostname.startswith("["):  # [::1]:8787
        hostname = hostname[1:].split("]")[0]
    else:
        hostname = hostname.split(":", 1)[0]
    hostname = hostname.rstrip(".")
    if not hostname:
        return False
    if hostname == "localhost" or (PUBLIC_HOST and hostname == PUBLIC_HOST):
        return True
    try:
        ipaddress.ip_address(hostname)
    except ValueError:
        return False  # some *name*: only PUBLIC_HOST is known-safe, the rest could rebind
    return True


def _reject_constant(value: str):
    """json.loads accepts Infinity/NaN; they are not JSON, and json.dumps would emit them as
    bare tokens no browser can parse — one stored Infinity freezes /api/state for good."""
    raise ValueError(f"invalid JSON constant: {value}")


def _finite_float(value: str) -> float:
    """parse_float hook: json.loads turns 1e400 into inf without complaint, so the literal
    token guard alone still lets a backup poison the db."""
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"number out of range: {value}")
    return number


class Handler(BaseHTTPRequestHandler):
    server_version = "NespressoStats/1.0"
    timeout = 30  # a client that stalls mid-request drops its own thread, not the server

    def log_message(self, *args):  # keep the console clean
        pass

    def _send(self, code, payload=None, ctype="application/json", cache=None):
        if payload is None:
            body = b""
        elif isinstance(payload, bytes):
            body = payload
        elif isinstance(payload, str):
            body = payload.encode()
        else:
            body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        # The dashboard must not be frameable: a hostile page could otherwise overlay it and
        # borrow the owner's clicks — the Origin guard does not help there, a click inside the
        # iframe is same-origin. No script-src/style-src: the frontend uses inline handlers, so
        # a strict policy would need a rewrite; these four cost nothing and cover the rest.
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy",
                         "frame-ancestors 'none'; base-uri 'none'; object-src 'none'; "
                         "form-action 'self'")
        if cache:
            self.send_header("Cache-Control", cache)
        else:
            # api JSON and the page itself are live data — a full backup or the ntfy host must
            # never land in a browser's disk cache; /static carries its own max-age instead
            self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _body(self) -> dict:
        if self.headers.get("Transfer-Encoding"):
            # chunked bodies are not read: treating them as {} made /api/settings answer ok
            self._send(400, {"error": "chunked bodies are not supported"})
            raise ConnectionError("chunked body")
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            self._send(400, {"error": "invalid Content-Length"})
            raise ConnectionError("invalid Content-Length")
        if length < 0:
            self._send(400, {"error": "invalid Content-Length"})
            raise ConnectionError("invalid Content-Length")
        if length > 10 * 1024 * 1024:  # photos come in at ~1024px; anything bigger is abuse
            self._send(413, {"error": "body too large"})
            raise ConnectionError("body too large")
        data = json.loads(self.rfile.read(length) or b"{}", parse_constant=_reject_constant,
                          parse_float=_finite_float)
        return data if isinstance(data, dict) else {}  # a non-dict body is just a bad payload

    def _conn(self) -> sqlite3.Connection:
        return connect()

    def _forwarded_host(self) -> str:
        """X-Forwarded-Host is whatever the client sent, so it counts only when the request
        comes from a declared proxy address (TRUST_PROXY). Trusting it from any peer handed a
        DNS-rebinding page the whole API."""
        return forwarded_host(self.headers.get("X-Forwarded-Host"), self.client_address[0])

    def _host_ok(self) -> bool:
        if host_allowed(self.headers.get("Host"), self._forwarded_host()):
            return True
        print(f"rejected host: {self.headers.get('Host')!r}", file=sys.stderr)
        self._send(403, {"error": "request host not allowed"})
        return False

    def _authorized(self) -> bool:
        """AUTH_TOKEN unset → every /api route is open (the LAN-trust model). When set, a
        request needs `Authorization: Bearer <token>`; the constant-time compare keeps a
        wrong token from being probed byte by byte."""
        if not AUTH_TOKEN:
            return True
        got = self.headers.get("Authorization", "")
        return hmac.compare_digest(got.encode("utf-8"), f"Bearer {AUTH_TOKEN}".encode("utf-8"))

    def _api_gatekeeper(self) -> bool:
        if not self._authorized():
            self._send(401, {"error": "authorization required (Bearer token)"})
            return False
        return self._host_ok()

    def do_GET(self):
        url = urlparse(self.path)
        if url.path.startswith("/api") and not self._api_gatekeeper():
            return
        if url.path in ("/", "/index.html"):
            self._send(200, INDEX.read_bytes(), "text/html; charset=utf-8")
            return
        if url.path.startswith("/static/"):
            self._serve_static(url.path)
            return
        if url.path in ("/api/state", "/api/stats", "/api/export", "/api/languages"):
            conn = None
            try:
                if url.path == "/api/state":
                    conn = self._conn()
                    self._send(200, current_state(conn))
                elif url.path == "/api/stats":
                    conn = self._conn()
                    self._send(200, brew_stats(conn))
                elif url.path == "/api/languages":
                    self._send(200, available_languages())
                else:
                    conn = self._conn()
                    self._send(200, export_data(conn))
                return
            except sqlite3.Error as err:  # e.g. 'database is locked' after busy_timeout
                if conn is not None:
                    conn.rollback()  # same shape as do_DELETE: keep the write lock free
                self._send(503, {"error": str(err)})
                return
        self._send(404, {"error": "not found"})

    def _serve_static(self, path: str):
        static = (ROOT / "static").resolve()
        target = (static / path[len("/static/"):]).resolve()
        try:
            target.relative_to(static)
        except ValueError:
            self._send(403, {"error": "forbidden"})
            return
        if not target.is_file():
            self._send(404, {"error": "not found"})
            return
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        # Photos and translation files change only with a deploy — let the browser hold them.
        self._send(200, target.read_bytes(), ctype, cache="public, max-age=3600")

    def _same_origin(self) -> bool:
        origin = self.headers.get("Origin")
        if origin_allowed(origin, self.headers.get("Host"), self._forwarded_host()):
            return True
        # Kept out of the access log (log_message is silenced), so name it here: a proxy
        # that rewrites Host without X-Forwarded-Host would otherwise 403 silently.
        print(f"cross-origin rejected: origin={origin!r} host={self.headers.get('Host')!r}",
              file=sys.stderr)
        self._send(403, {"error": "cross-origin request rejected"})
        return False

    def do_POST(self):
        url = urlparse(self.path)
        if not url.path.startswith("/api"):
            self._send(404, {"error": "not found"})  # never read a body no route will use
            return
        if not self._api_gatekeeper():
            return
        if not self._same_origin():
            return
        try:
            payload = self._body()
        except (ValueError, RecursionError):  # bad JSON, bad UTF-8, Infinity, deep nesting
            self._send(400, {"error": "invalid json"})
            return
        except ConnectionError:
            return
        conn = self._conn()
        try:
            if url.path == "/api/capsules":
                self._upsert_capsule(conn, payload)
            elif url.path == "/api/brew":
                self._brew(conn, payload)
            elif url.path == "/api/brew-detected":
                capsule = payload.get("capsule")
                result = brew_detected(conn, payload.get("family"), payload.get("source", "auto"),
                                       capsule if isinstance(capsule, str) else None)
                self._send(200, result)
            elif url.path == "/api/resolve":
                self._send(200, resolve_pending(
                    conn, int(payload["capsule_id"]), payload.get("brew_id")
                ))
            elif url.path == "/api/identify":
                image = payload.get("image")
                color = payload.get("color")
                self._send(200, identify(conn, color if isinstance(color, str) else "",
                                         image if isinstance(image, str) else None))
            elif url.path == "/api/dismiss":
                self._send(200, dismiss_pending(conn, int(payload["brew_id"])))
            elif url.path == "/api/brews":
                self._send(200, set_brew_capsule(
                    conn, int(payload["brew_id"]), int(payload["capsule_id"])
                ))
            elif url.path == "/api/order":
                set_capsule_order(conn, payload["ids"])
                self._send(200, {"ok": True})
            elif url.path == "/api/setup":
                self._send(200, save_setup(conn, payload.get("counts")))
            elif url.path == "/api/maintenance":
                self._send(200, log_maintenance(conn, payload.get("task")))
            elif url.path == "/api/import":
                self._send(200, import_data(conn, payload))
            elif url.path == "/api/notify-test":
                stored = get_setting(conn, "ntfy_url")
                wanted = payload.get("url")
                target = (wanted if isinstance(wanted, str) else "") or stored
                if not target:
                    raise ValueError("no ntfy topic URL configured")
                if target != stored:
                    ntfy_host_ok(target)  # a client-chosen target is restricted
                err = ntfy_send(target, "Test notification — your Nespresso dashboard is wired up.",
                                title="Nespresso - test")
                if err:  # the detail stays server-side: it names hosts/ports a probe could map
                    print(f"notify test failed: {err}", file=sys.stderr)
                self._send(200, {"ok": err is None})
            elif url.path == "/api/settings":
                if not any(k in payload for k in ("machine_name", "machine_model", "machine_image",
                                                  "machine_line", "sleeve_size", "clean_days",
                                                  "descale_days", "ntfy_url")):
                    raise ValueError("no settings in payload")  # an empty body must not answer ok
                # validate before writing anything: a rejected field must not leave a half-applied
                # change (and an open transaction) behind
                if "machine_line" in payload and payload["machine_line"] not in FAMILIES:
                    raise ValueError("unknown capsule system")
                for key in ("clean_days", "descale_days"):
                    if key in payload and not (str(payload[key]).isdigit()
                                               and int(payload[key]) > 0):
                        raise ValueError(f"{key} must be a positive whole number of days")
                if payload.get("ntfy_url"):  # empty clears the topic; anything else is checked
                    payload["ntfy_url"] = ntfy_url_ok(str(payload["ntfy_url"]))
                for key in ("machine_name", "machine_model", "machine_image", "sleeve_size",
                            "clean_days", "descale_days", "ntfy_url"):
                    if key in payload:
                        conn.execute("INSERT OR REPLACE INTO settings VALUES (?, ?)", (key, payload[key]))
                if "machine_line" in payload:
                    conn.execute("INSERT OR REPLACE INTO settings VALUES ('machine_line', ?)",
                                 (valid_line(payload["machine_line"]),))
                conn.commit()
                self._send(200, {"ok": True})
            else:
                self._send(404, {"error": "not found"})
                return
            if url.path not in ("/api/identify", "/api/notify-test"):
                notify_async()  # a state change may have crossed a reminder threshold
        except (ValueError, KeyError, TypeError, OverflowError, sqlite3.Error) as err:  # bad payload types
            # never leave a half-applied request holding the write lock other requests wait for
            conn.rollback()
            self._send(400, {"error": str(err)})

    def _upsert_capsule(self, conn, payload):
        fields = {k: payload.get(k, "") for k in ("name", "family", "color", "image", "notes")}
        fields["sku"] = str(payload.get("sku") or "").strip()
        if not fields["name"] or not fields["family"]:
            raise ValueError("name and family are required")
        count = max(0, int(payload.get("count", 0) or 0))
        price = max(0.0, float(payload.get("price") or 0))
        # "Infinity"/"inf" as a string reaches float() too, and a finite value above the
        # restore threshold would be silently zeroed by the next start
        if not math.isfinite(price) or price > 1e12:
            raise ValueError("price must be a finite number")
        # `or 2` would swallow an explicit 0 ("never warn"), so test for None instead
        threshold = payload.get("threshold")
        threshold = max(0, int(threshold)) if threshold is not None else 2
        intensity = max(0, min(13, int(payload.get("intensity") or 0)))
        special = 1 if payload.get("special") else 0
        if payload.get("id"):
            cur = conn.execute(
                """UPDATE capsules SET name=:name, sku=:sku, family=:family, color=:color,
                   image=:image, notes=:notes, count=:count, price=:price,
                   threshold=:threshold, intensity=:intensity, special=:special WHERE id=:id""",
                {**fields, "count": count, "price": price, "threshold": threshold,
                 "intensity": intensity, "special": special, "id": payload["id"]},
            )
            if cur.rowcount == 0:
                raise ValueError("capsule not found")
        else:
            # A new capsule belongs to the machine in use, so the dashboard keeps showing it.
            conn.execute(
                """INSERT INTO capsules (name, sku, family, color, image, notes, count, price, threshold, intensity, special, line)
                   VALUES (:name, :sku, :family, :color, :image, :notes, :count, :price, :threshold, :intensity, :special, :line)""",
                {**fields, "count": count, "price": price, "threshold": threshold,
                 "intensity": intensity, "special": special, "line": machine_line(conn)},
            )
        conn.commit()
        self._send(200, {"ok": True})

    def _brew(self, conn, payload):
        capsule_id = int(payload["capsule_id"])
        delta = int(payload.get("delta", -1))
        row = conn.execute("SELECT name, family, line FROM capsules WHERE id=?", (capsule_id,)).fetchone()
        if row is None:
            raise ValueError("capsule not found")
        if payload.get("log") and row["line"] and row["line"] != machine_line(conn):
            raise ValueError("capsule belongs to the other capsule system")
        delta = dec(conn, capsule_id, delta)  # what the count actually changed by (clamped at 0)
        if payload.get("log"):
            source = payload.get("source", "manual")
            if source in MAINTENANCE:  # a logged brew must not pose as an upkeep event
                source = "manual"
            log_brew(conn, capsule_id, row["family"], source, delta=delta)
        conn.commit()
        self._send(200, {"ok": True, "capsule": row["name"]})

    def do_DELETE(self):
        url = urlparse(self.path)
        if not url.path.startswith("/api"):
            self._send(404, {"error": "not found"})
            return
        if not self._api_gatekeeper():
            return
        if not self._same_origin():
            return
        id_ = parse_qs(url.query).get("id", [None])[0]
        if not id_ or not id_.isdigit():
            self._send(400, {"error": "id required"})
            return
        conn = self._conn()
        try:
            if url.path == "/api/capsules":
                try:
                    result = delete_capsule(conn, int(id_))
                except ValueError as err:
                    self._send(409, {"error": str(err)})
                    return
                notify_async()  # deleting can end a low-stock episode
                self._send(200, result)
                return
            if url.path == "/api/brews":
                try:
                    result = undo_brew(conn, int(id_))
                except ValueError as err:
                    self._send(409, {"error": str(err)})
                    return
                notify_async()  # undo can end or start a low-stock episode
                self._send(200, result)
                return
            self._send(404, {"error": "not found"})
        except sqlite3.Error as err:  # e.g. 'database is locked' after busy_timeout
            conn.rollback()
            self._send(503, {"error": str(err)})


def selftest() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        conn = connect(Path(tmp) / "t.db")
        init_db(conn, CATALOG)
        assert conn.execute("SELECT COUNT(*) FROM capsules").fetchone()[0] > 0
        # a fresh seed is not "set up": the first-run stock-take dialog must open
        assert not conn.execute("SELECT 1 FROM settings WHERE key='setup_done'").fetchone()
        # a catalogue entry without a sku falls back to name matching — that is the delisted-
        # capsule blind spot, so every seed entry must carry one. Duplicates would make one
        # capsule look owned twice (sku is the identity), so catch those here too.
        seed = local_catalogue()
        assert all(c.get("sku") for c in seed)
        skus = [c["sku"] for c in seed]
        assert len(skus) == len(set(skus)), "duplicate sku in capsules.json"
        # every catalogue photo the dashboard points at actually ships with the repo
        for entry in known_catalogue():
            image = entry.get("image", "")
            if image.startswith("/static/"):
                assert (ROOT / image.lstrip("/")).exists(), f"missing catalogue image {image}"

        # known-capsule picker: a fully seeded inventory has nothing left to offer
        assert current_state(conn)["known"] == []
        other = conn.execute(
            "SELECT id, name, color FROM capsules WHERE line='vertuo' AND name NOT IN"
            " ('Fortado','Melozio','Intenso') LIMIT 1"
        ).fetchone()
        conn.execute("DELETE FROM capsules WHERE id=?", (other["id"],))
        known = current_state(conn)["known"]
        assert [k["name"] for k in known] == [other["name"]], known
        assert known[0]["color"] == other["color"] and known[0]["image"], known

        # sku identity: a store rename must not make a capsule the owner already has look new
        sku_entry = next(c for c in known_catalogue()
                         if c.get("sku") and entry_line(c) == "vertuo" and c["name"] != other["name"])
        conn.execute(
            "INSERT INTO capsules (name, sku, family, color, image, intensity, special, line)"
            " VALUES (?, ?, 'Mug', '#000000', '', 0, 0, 'vertuo')",
            ("Renamed " + sku_entry["name"], sku_entry["sku"]),
        )
        assert all(k.get("sku") != sku_entry["sku"] for k in current_state(conn)["known"])

        # the one-time backfill renames a pre-sku row and stamps its sku
        old_name = next(iter(CATALOGUE_RENAMES))
        new_name = CATALOGUE_RENAMES[old_name]
        conn.execute("DELETE FROM capsules WHERE name = ?", (new_name,))
        conn.execute(
            "INSERT INTO capsules (name, family, color, image, intensity, special, line, sku)"
            " VALUES (?, 'Espresso', '#000000', '', 0, 0, 'original', '')",
            (old_name,),
        )
        backfill_skus(conn)
        assert conn.execute("SELECT sku FROM capsules WHERE name = ?", (new_name,)).fetchone()["sku"], \
            "rename backfill did not stamp a sku"
        assert not conn.execute("SELECT 1 FROM capsules WHERE name = ?", (old_name,)).fetchone()

        # the model misspells or half-reads what it prints, and a read name beats the shortlist
        if conn.execute("SELECT 1 FROM capsules WHERE name='Voltesso'").fetchone():
            assert match_capsule(conn, "VOLTESO")["name"] == "Voltesso"
            assert match_capsule(conn, "voltesso")["name"] == "Voltesso"
        if conn.execute("SELECT 1 FROM capsules WHERE name='Double Espresso Chiaro'").fetchone():
            assert match_capsule(conn, "CHIARO")["name"] == "Double Espresso Chiaro"
            assert match_capsule(conn, "Double Espresso") is None  # fits three capsules
        assert match_capsule(conn, "Definitely Not A Capsule") is None
        assert match_capsule(conn, "") is None
        # a transcription only identifies a capsule when the whole name is in it
        assert capsule_names_in(conn, "DOUBLE ESPRESSO 80 ML RECYCLE ME") == []
        if conn.execute("SELECT 1 FROM capsules WHERE name='Double Espresso Chiaro'").fetchone():
            assert capsule_names_in(conn, "DOUBLE ESPRESSO CHIARO RECYCLE ME 80 ML")[0]["name"] \
                == "Double Espresso Chiaro"
            # the pod prints its name twice, so a transcription can come back reordered
            assert capsule_names_in(conn, "CHIARO DOUBLE ESPRESSO RECYCLE ME")[0]["name"] \
                == "Double Espresso Chiaro"
        if conn.execute("SELECT 1 FROM capsules WHERE name='Voltesso'").fetchone():
            # the model drops a letter but the pod is still identifiable
            assert capsule_names_in(conn, "VOLTESO ESPRESSO RECYCLE ME")[0]["name"] == "Voltesso"
        if conn.execute("SELECT 1 FROM capsules WHERE name='Melozio Go'").fetchone():
            assert capsule_names_in(conn, "MELOZIO GO RECYCLE ME")[0]["name"] == "Melozio Go"

        # the vision backend never fetches a client-suggested URL: only data: images pass,
        # nothing else reaches the network (port 9 refuses = still a network-free selftest)
        g = globals()
        old_v, g["VISION_BASE_URL"] = VISION_BASE_URL, "http://127.0.0.1:9/v1"
        old_m, g["VISION_MODEL"] = VISION_MODEL, "test-model"
        r = identify(conn, "#000000", "http://169.254.169.254/latest/meta-data")
        assert r["vision"] is None, r["vision"]  # dropped before any fetch
        r = identify(conn, "#000000", "data:image/png;base64,aGk=")
        assert r["vision"] and r["vision"].get("error"), r["vision"]  # the backend was reached

        # a failing fetch answers a generic error: the backend host/port stays server-side
        def dead(req):
            raise RuntimeError(f"cannot reach {g['VISION_BASE_URL']}/chat/completions")
        r = identify(conn, "#000000", "data:image/png;base64,aGk=", fetch=dead)
        assert r["vision"]["error"] == "vision backend unreachable", r["vision"]
        assert "127.0.0.1" not in json.dumps(r["vision"]), r["vision"]

        # the happy path (reply parsing, the single-quote repair, the "the catalogue knows it
        # but you do not own it" hint) with a canned responder — still no network, and the
        # port-9 case above only ever proved the failure path
        own_name = conn.execute(
            "SELECT name FROM capsules WHERE line='vertuo' ORDER BY id LIMIT 1").fetchone()[0]
        canned = lambda body: identify(
            conn, "#000000", "data:image/png;base64,aGk=",
            fetch=lambda req, b=body: b)
        r = canned(json.dumps({"text": own_name.upper() + " 230 ML", "reason": "read"}))
        assert r["vision"]["name"] == own_name, r["vision"]  # read off the pod wins
        assert r["candidates"][0]["name"] == own_name, r["candidates"]
        # small models wrap JSON in fences and quote with single quotes
        r = canned("```json\n{'text': '', 'name': %r, 'reason': 'x'}\n```" % own_name)
        assert r["vision"]["name"] == own_name, r["vision"]
        r = canned("no json at all")
        assert r["vision"]["error"] == "unparseable", r["vision"]
        # a backend answering content:null, or non-string text/name fields, must not raise
        r = canned(None)
        assert r["vision"]["error"] == "unparseable", r["vision"]
        r = canned(json.dumps({"text": ["a"], "name": 7}))
        assert "error" not in r["vision"], r["vision"]
        missing = next((c["name"] for c in known_catalogue()
                        if entry_line(c) == "vertuo" and c["name"] and not conn.execute(
                            "SELECT 1 FROM capsules WHERE line='vertuo' AND name=?",
                            (c["name"],)).fetchone()), None)
        if missing:
            r = canned(json.dumps({"text": missing.upper(), "reason": "read"}))
            assert r["vision"]["not_owned"] is True, r["vision"]
        g["VISION_BASE_URL"], g["VISION_MODEL"] = old_v, old_m

        # single capsule of a family → auto decrement (Fortado is the only Gran Lungo)
        conn.execute("UPDATE capsules SET count = 3 WHERE name = 'Fortado'")
        conn.execute("UPDATE capsules SET count = 0 WHERE family != 'Gran Lungo'")
        res = brew_detected(conn, "3")  # cloud family id for Gran Lungo
        assert res["action"] == "decremented" and res["capsule"] == "Fortado", res
        assert conn.execute("SELECT count FROM capsules WHERE name='Fortado'").fetchone()[0] == 2

        # an exact capsule name (Stream Deck key) decrements without a family guess
        conn.execute("UPDATE capsules SET count = 2 WHERE name = 'Intenso'")
        res = brew_detected(conn, None, capsule="Intenso")
        assert res["action"] == "decremented" and res["capsule"] == "Intenso", res
        assert conn.execute("SELECT count FROM capsules WHERE name='Intenso'").fetchone()[0] == 1
        # an unmatchable name falls back to the family rule (Fortado is the only Gran Lungo)
        assert brew_detected(conn, "Gran Lungo", capsule="Nope")["action"] == "decremented"

        # multiple candidates → pending, then resolve
        conn.execute("UPDATE capsules SET count = 2 WHERE name IN ('Melozio','Intenso')")
        res = brew_detected(conn, "Mug")
        assert res["action"] == "pending" and "Melozio" in res["candidates"], res
        melozio = conn.execute("SELECT id FROM capsules WHERE name='Melozio'").fetchone()[0]
        resolve_pending(conn, melozio)
        assert conn.execute("SELECT count FROM capsules WHERE name='Melozio'").fetchone()[0] == 1

        # the dashboard always names the pending brew (resolve(id, brew_id)); that path must
        # resolve instead of raising on the brew row it just looked up
        conn.execute("UPDATE capsules SET count = 2 WHERE name IN ('Melozio','Intenso')")
        brew_detected(conn, "Mug")
        pend = conn.execute("SELECT id FROM brews WHERE capsule_id IS NULL AND delta < 0"
                            " ORDER BY id DESC LIMIT 1").fetchone()[0]
        resolved = resolve_pending(conn, melozio, pend)
        assert resolved["action"] == "resolved" and resolved["capsule"], resolved
        assert resolved["capsule"] == "Melozio", resolved  # the capsule's name, not its family

        # count never goes below zero, and a multi-capsule family stays pending
        conn.execute("UPDATE capsules SET count = 0")
        conn.execute("UPDATE capsules SET count = 1 WHERE name IN ('Melozio','Intenso')")
        for _ in range(3):
            res = brew_detected(conn, "Mug")
            assert res["action"] == "pending", res
        assert conn.execute("SELECT count FROM capsules WHERE name='Melozio'").fetchone()[0] == 1

        # out of stock family is not treated as a candidate
        conn.execute("UPDATE capsules SET count = 0")
        assert brew_detected(conn, "Gran Lungo")["action"] == "out-of-stock"

        # a pending queued on the other line must not leak onto this one, and must not be
        # resolvable against this line's capsule
        conn.execute("UPDATE capsules SET count = 1 WHERE line = 'original'")
        conn.execute("INSERT OR REPLACE INTO settings VALUES ('machine_line', 'original')")
        assert brew_detected(conn, None)["action"] == "pending"  # OL reports no cup size
        foreign = conn.execute("SELECT id FROM brews WHERE capsule_id IS NULL"
                               " AND line = 'original' ORDER BY id DESC LIMIT 1").fetchone()
        assert foreign, "a familyless pending must record its line"
        conn.execute("INSERT OR REPLACE INTO settings VALUES ('machine_line', 'vertuo')")
        assert foreign["id"] not in [p["id"] for p in current_state(conn)["pending"]]
        try:
            resolve_pending(conn, melozio, foreign["id"])
            raise AssertionError("expected ValueError for the other line's pending")
        except ValueError:
            pass
        conn.execute("DELETE FROM brews WHERE id = ?", (foreign["id"],))

        # colour ranking: an exact colour match ranks first
        conn.execute("UPDATE capsules SET color='#26415e' WHERE name='Melozio'")
        conn.execute("UPDATE capsules SET color='#ff0000' WHERE name='Intenso'")
        ranked = rank_by_color(conn, "#26415e")
        assert ranked[0]["name"] == "Melozio", ranked[:3]
        assert [r["name"] for r in rank_by_color(conn, "#ff0000")][0] == "Intenso"
        assert identify(conn, "#26415e")["candidates"][0]["name"] == "Melozio"
        assert hex_to_rgb("#abc") == (170, 187, 204)
        assert color_distance("#000000", "#ffffff") > color_distance("#000000", "#111111")

        # restock logs an event; undo reverses the count and removes it
        conn.execute("UPDATE capsules SET count = 0")
        melozio = conn.execute("SELECT id FROM capsules WHERE name='Melozio'").fetchone()[0]
        log_brew(conn, melozio, "Mug", "manual", delta=10)
        dec(conn, melozio, 10)
        conn.commit()
        assert conn.execute("SELECT count FROM capsules WHERE id=?", (melozio,)).fetchone()[0] == 10
        rid = conn.execute("SELECT id FROM brews ORDER BY id DESC LIMIT 1").fetchone()[0]
        undo_brew(conn, rid)
        assert conn.execute("SELECT count FROM capsules WHERE id=?", (melozio,)).fetchone()[0] == 0

        # reassigning a brew moves the decrement to the corrected capsule
        intenso = conn.execute("SELECT id FROM capsules WHERE name='Intenso'").fetchone()[0]
        conn.execute("UPDATE capsules SET count = 5")
        bid = log_brew(conn, melozio, "Mug", "manual")
        dec(conn, melozio)
        conn.commit()
        assert conn.execute("SELECT count FROM capsules WHERE id=?", (melozio,)).fetchone()[0] == 4
        set_brew_capsule(conn, bid, intenso)
        assert conn.execute("SELECT count FROM capsules WHERE id=?", (melozio,)).fetchone()[0] == 5
        assert conn.execute("SELECT count FROM capsules WHERE id=?", (intenso,)).fetchone()[0] == 4
        assert conn.execute("SELECT capsule_id FROM brews WHERE id=?", (bid,)).fetchone()[0] == intenso
        assert len(brew_stats(conn)["brews"]) >= 1

        # a brew cannot be reassigned to the other capsule system either
        foreign_capsule = conn.execute(
            "SELECT id FROM capsules WHERE line='original' LIMIT 1").fetchone()[0]
        try:
            set_brew_capsule(conn, bid, foreign_capsule)
            raise AssertionError("expected ValueError for the other line's capsule")
        except ValueError:
            pass

        # stats are line-scoped: the other line's history must not feed this machine's numbers
        other_line = conn.execute(
            "SELECT id FROM capsules WHERE line='original' LIMIT 1").fetchone()[0]
        log_brew(conn, other_line, "Espresso", "manual")
        seen = {b["capsule_id"] for b in brew_stats(conn)["brews"]}
        assert intenso in seen and other_line not in seen, seen
        conn.execute("INSERT OR REPLACE INTO settings VALUES ('machine_line', 'original')")
        assert other_line in {b["capsule_id"] for b in brew_stats(conn)["brews"]}
        conn.execute("INSERT OR REPLACE INTO settings VALUES ('machine_line', 'vertuo')")
        # the activity list follows the same rule, and carries capsule_id (the UI preselects
        # the brew's capsule from it — otherwise "change" reassigns it to the first tile)
        activity = current_state(conn)["brews"]
        assert all("capsule_id" in b for b in activity), activity
        assert other_line not in {b["capsule_id"] for b in activity}, activity

        # an unknown brew (no capsule) counts for the line in use; a brew orphaned by a
        # pre-2026 capsule deletion has no line and must not be counted for either
        probe = conn.execute(
            "INSERT INTO brews (capsule_id, family, ts, source, delta)"
            " VALUES (99999, 'Mug', ?, 'manual', -1)", (now_iso(),)).lastrowid
        unknown = conn.execute(
            "INSERT INTO brews (capsule_id, family, ts, source, delta)"
            " VALUES (NULL, NULL, ?, 'auto', -1)", (now_iso(),)).lastrowid
        seen = {b["capsule_id"] for b in brew_stats(conn)["brews"]}
        assert None in seen and 99999 not in seen, seen
        conn.execute("DELETE FROM brews WHERE id IN (?, ?)", (probe, unknown))

        # deleting a capsule with brew history would orphan its rows, so it is refused;
        # a capsule that was never used still deletes
        try:
            delete_capsule(conn, intenso)
            raise AssertionError("expected ValueError for a capsule with brew history")
        except ValueError:
            pass
        assert conn.execute("SELECT 1 FROM capsules WHERE id=?", (intenso,)).fetchone()
        conn.execute("INSERT INTO capsules (name, sku, family, color, line)"
                     " VALUES ('Never used', '', 'Mug', '#000000', 'vertuo')")
        unused = conn.execute("SELECT id FROM capsules WHERE name='Never used'").fetchone()[0]
        assert delete_capsule(conn, unused)["ok"]
        assert not conn.execute("SELECT 1 FROM capsules WHERE id=?", (unused,)).fetchone()

        # a mutating request from another site is refused; native clients send no Origin
        assert origin_allowed(None, "ncs.khmls.net")
        assert origin_allowed("https://ncs.khmls.net", "ncs.khmls.net")
        assert origin_allowed("https://ncs.khmls.net", "127.0.0.1:8787", "ncs.khmls.net")
        assert not origin_allowed("https://evil.example", "ncs.khmls.net")
        assert not origin_allowed("null", "ncs.khmls.net")  # sandboxed / file:// page

        # Host allowlist (DNS rebinding): the Origin guard would trust a rebinding page's
        # name (it matches the request's own Host), so names are refused unless allowed.
        # IPs, localhost and PUBLIC_HOST pass — direct LAN use and the healthcheck keep working.
        assert host_allowed("127.0.0.1:8787") and host_allowed("192.168.70.200:8787")
        assert host_allowed("[::1]:8787") and host_allowed("localhost:8892")
        assert not host_allowed("attacker.com:8787")  # a rebindable name
        assert not host_allowed("ncs.khmls.net")  # named deployments need PUBLIC_HOST
        g["PUBLIC_HOST"] = "ncs.khmls.net"
        assert host_allowed("ncs.khmls.net", forwarded="ncs.khmls.net")
        assert host_allowed("ncs.khmls.net") and not host_allowed("evil.example:80")
        g["PUBLIC_HOST"] = ""
        assert not host_allowed("") and not host_allowed(None)
        # the handler refuses the rebinding request even though Origin matches its own Host
        h4 = Handler.__new__(Handler)
        h4.headers = {"Host": "attacker.com:8787", "Origin": "http://attacker.com:8787"}
        h4.client_address = ("192.168.70.9", 5000)
        gate_codes = []
        h4._send = lambda code, *a, **k: gate_codes.append(code)
        assert h4._api_gatekeeper() is False and gate_codes == [403], gate_codes

        # X-Forwarded-Host is client-controlled: honouring it from any peer let a rebinding
        # page launder its name past the allowlist. Only a request *from* a declared proxy
        # address may speak for one, and the last hop is the value that proxy appended.
        h4.headers = {"Host": "attacker.com:8787", "Origin": "http://attacker.com:8787",
                      "X-Forwarded-Host": "127.0.0.1"}
        h4.client_address = ("192.168.70.9", 5000)  # not the proxy: the header is a forgery
        gate_codes.clear()
        assert h4._api_gatekeeper() is False and gate_codes == [403], gate_codes
        g["TRUSTED_PROXIES"] = [ipaddress.ip_network("192.168.70.10/32")]
        h4.client_address = ("192.168.70.10", 5000)  # the declared proxy itself
        h4.headers = {"Host": "backend", "X-Forwarded-Host": "ncs.khmls.net"}
        g["PUBLIC_HOST"] = "ncs.khmls.net"
        gate_codes.clear()
        assert h4._api_gatekeeper() is True and gate_codes == [], gate_codes
        # the peer check, not just a non-empty list, is what makes the header trusted
        h4.client_address = ("192.168.70.9", 5000)
        h4.headers = {"Host": "attacker.com:8787", "X-Forwarded-Host": "127.0.0.1"}
        gate_codes.clear()
        assert h4._api_gatekeeper() is False and gate_codes == [403], gate_codes
        assert forwarded_host("a:1, ncs.khmls.net", "192.168.70.10") == "ncs.khmls.net"
        assert forwarded_host("ncs.khmls.net", "not-an-ip") == ""
        # trust covers the header only, not a Host the proxy itself would have refused
        h4.headers = {"Host": "backend", "X-Forwarded-Host": "evil.example"}
        gate_codes.clear()
        assert h4._api_gatekeeper() is False and gate_codes == [403], gate_codes
        # an operator value that names no address fails closed instead of trusting everyone
        assert _proxy_nets("true") == [] and _proxy_nets("192.168.70.10, 10.0.0.0/8") == [
            ipaddress.ip_network("192.168.70.10/32"), ipaddress.ip_network("10.0.0.0/8")]
        g["TRUSTED_PROXIES"] = []
        h4.headers = {"Host": "backend", "X-Forwarded-Host": "ncs.khmls.net"}
        gate_codes.clear()
        assert h4._api_gatekeeper() is False and gate_codes == [403], gate_codes
        g["PUBLIC_HOST"] = ""

        # AUTH_TOKEN: unset = open (the default), set = Bearer header required on /api/*
        h5 = Handler.__new__(Handler)
        h5._send = h4._send
        h5.headers = {}
        assert h5._authorized()  # no token configured
        g["AUTH_TOKEN"] = "s3cret"
        assert h5._authorized() is False  # no Authorization header
        h5.headers = {"Authorization": "Bearer s3cret"}
        assert h5._authorized()
        h5.headers = {"Authorization": "Bearer s3crets"}  # one byte off
        assert h5._authorized() is False
        h5.headers = {"Authorization": "s3cretion"}
        assert h5._authorized() is False  # wrong scheme
        gate_codes.clear()
        h5.headers = {"Host": "127.0.0.1:8787"}
        assert h5._api_gatekeeper() is False and gate_codes == [401], gate_codes
        g["AUTH_TOKEN"] = ""

        # resolving only works on genuinely pending brews — an already-assigned id is refused
        try:
            resolve_pending(conn, intenso, bid)
            raise AssertionError("expected ValueError for non-pending brew")
        except ValueError:
            pass

        # translation files are discovered for the language picker
        langs = available_languages()
        assert [l["code"] for l in langs][:2] == ["en", "de"], langs
        assert {l["code"]: l["label"] for l in langs}["de"] == "Deutsch"
        assert {l["code"]: l["flag"] for l in langs}["de"] == "🇩🇪"

        # upkeep: logged as an event, kept out of pending brews, and drives the reminder
        assert all(m["due"] for m in current_state(conn)["maintenance"])  # nothing recorded yet
        log_maintenance(conn, "clean")
        ms = {m["task"]: m for m in current_state(conn)["maintenance"]}
        assert not ms["clean"]["due"] and ms["descale"]["due"], ms
        assert all(p["family"] for p in current_state(conn)["pending"]), "maintenance leaked into pending"
        # dismissing must only ever remove a queued brew — a maintenance event is also
        # capsule-less, and dropping it would claim the task was never done
        maintenance_id = conn.execute(
            "SELECT id FROM brews WHERE source = 'clean' ORDER BY id DESC LIMIT 1").fetchone()[0]
        dismiss_pending(conn, maintenance_id)
        assert conn.execute("SELECT 1 FROM brews WHERE id = ?", (maintenance_id,)).fetchone(), \
            "dismiss deleted a maintenance event"
        conn.execute("UPDATE brews SET ts = ? WHERE source = 'clean'", ("2000-01-01T00:00:00+00:00",))
        conn.commit()
        assert {m["task"]: m for m in current_state(conn)["maintenance"]}["clean"]["due"]
        # the interval is configurable, defaulting when unset or invalid
        conn.execute("INSERT OR REPLACE INTO settings VALUES ('clean_days', '30')")
        assert {m["task"]: m for m in current_state(conn)["maintenance"]}["clean"]["every_days"] == 30
        conn.execute("INSERT OR REPLACE INTO settings VALUES ('clean_days', 'lots')")
        assert {m["task"]: m for m in current_state(conn)["maintenance"]}["clean"]["every_days"] == 10
        try:
            log_maintenance(conn, "nonsense")
            raise AssertionError("expected ValueError for unknown task")
        except ValueError:
            pass

        # intensity seeds from the catalogue
        assert conn.execute("SELECT intensity FROM capsules WHERE name='Melozio'").fetchone()[0] == 6

        # manual drag order persists and wins over family/name ordering
        ids = [r[0] for r in conn.execute("SELECT id FROM capsules WHERE line='vertuo'")]
        set_capsule_order(conn, list(reversed(ids)))
        assert [c["id"] for c in current_state(conn)["capsules"]] == list(reversed(ids))

        # a garbled setting or timestamp (a hand-edited backup) must not brick /api/state
        conn.execute("INSERT OR REPLACE INTO settings VALUES ('capsule_order', '1,abc')")
        assert current_state(conn)["capsules"]
        conn.execute("UPDATE brews SET ts = 'not-a-date' WHERE source = 'clean'")
        assert current_state(conn)["maintenance"]
        conn.execute("UPDATE brews SET ts = ? WHERE source = 'clean'",
                     ("2000-01-01T00:00:00+00:00",))

        # migration is idempotent on an already-migrated db
        migrate(conn)

        # first-run stock-take: entered counts land, seed rows left at 0 are dropped (a row
        # with brew history is kept), and the install is marked set up
        setup_conn = connect(Path(tmp) / "setup.db")
        init_db(setup_conn, CATALOG)
        assert not setup_conn.execute("SELECT 1 FROM settings WHERE key='setup_done'").fetchone()
        ids = [r[0] for r in setup_conn.execute("SELECT id FROM capsules WHERE line='vertuo'")]
        other_ids = [r[0] for r in setup_conn.execute("SELECT id FROM capsules WHERE line='original'")]
        keep, brewed = ids[0], ids[1]
        log_brew(setup_conn, brewed, "Mug", "manual")
        setup_conn.commit()
        res = save_setup(setup_conn, {str(keep): 7, **{str(i): 0 for i in ids[1:]}})
        assert res["updated"] == len(ids) and res["removed"] == len(ids) - 2 + len(other_ids), res
        assert setup_conn.execute("SELECT count FROM capsules WHERE id=?", (keep,)).fetchone()[0] == 7
        assert setup_conn.execute("SELECT 1 FROM capsules WHERE id=?", (brewed,)).fetchone()
        # the other line's unused seed rows go too, so a later line switch starts from the
        # known picker instead of a wall of empty tiles
        assert not [i for i in other_ids
                    if setup_conn.execute("SELECT 1 FROM capsules WHERE id=?", (i,)).fetchone()]
        assert setup_conn.execute("SELECT value FROM settings WHERE key='setup_done'").fetchone()[0] == "1"
        try:
            save_setup(setup_conn, {})  # an empty payload must not mark an untouched seed done
            raise AssertionError("expected ValueError for empty counts")
        except ValueError:
            pass
        # an upgrade with stock already entered is set up on start instead of being asked
        upgrade = connect(Path(tmp) / "upgrade.db")
        init_db(upgrade, CATALOG)
        upgrade.execute("DELETE FROM settings WHERE key='setup_done'")
        upgrade.execute("UPDATE capsules SET count = 3 WHERE id = (SELECT MIN(id) FROM capsules)")
        upgrade.commit()
        init_db(upgrade, CATALOG)
        assert upgrade.execute("SELECT value FROM settings WHERE key='setup_done'").fetchone()[0] == "1"

        # a sku the catalogue added after the install launched lands on a blank row at startup
        conn.execute("UPDATE capsules SET sku = '' WHERE name = 'Peru Organic'")
        conn.commit()
        migrate(conn)
        assert conn.execute("SELECT sku FROM capsules WHERE name = 'Peru Organic'").fetchone()['sku'] == '7012.20'
        # …and a name both lines share gets each line's own sku, never the other's
        names = "('Colombia', 'Kahawa Ya Congo')"
        conn.execute(f"UPDATE capsules SET sku = '' WHERE name IN {names}")
        conn.commit()
        fill_empty_skus(conn)
        got = {(r['name'], r['line']): r['sku'] for r in conn.execute(
            f"SELECT name, line, sku FROM capsules WHERE name IN {names}")}
        assert len(got) >= 4 and all(got.values()), got  # both lines present, all stamped
        assert got[('Colombia', 'vertuo')] != got[('Colombia', 'original')], got
        assert got[('Kahawa Ya Congo', 'vertuo')] != got[('Kahawa Ya Congo', 'original')], got

        # backup: export → wipe → import restores everything; a bad upload rolls back
        backup = export_data(conn)
        assert backup["capsules"] and backup["brews"], backup.keys()
        conn.executescript("DELETE FROM capsules; DELETE FROM brews; DELETE FROM settings")
        assert conn.execute("SELECT COUNT(*) FROM capsules").fetchone()[0] == 0
        assert import_data(conn, backup)["capsules"] == len(backup["capsules"])
        assert conn.execute("SELECT COUNT(*) FROM brews").fetchone()[0] == len(backup["brews"])
        assert conn.execute("SELECT value FROM settings WHERE key='sleeve_size'").fetchone()[0] == "10"
        # restoring a pre-feature backup must not trigger the first-run wizard either
        assert conn.execute("SELECT value FROM settings WHERE key='setup_done'").fetchone()[0] == "1"
        try:
            import_data(conn, {"capsules": []})  # not a backup (no brews/settings)
            raise AssertionError("expected ValueError for non-backup")
        except ValueError:
            pass
        try:
            import_data(conn, {**backup, "brews": [{"no_such_column": 1}]})
            raise AssertionError("expected import failure")
        except (ValueError, sqlite3.Error):
            pass
        # a row that is not an object, and a file that is not one of ours, are both a 400 (the
        # row would otherwise raise AttributeError and kill the request thread)
        for bad in ({**backup, "brews": ["not a row"]}, {**backup, "format": "other-backup"}):
            try:
                import_data(conn, bad)
                raise AssertionError(f"expected ValueError for {bad.get('format', 'row')}")
            except ValueError:
                pass
        assert conn.execute("SELECT COUNT(*) FROM capsules").fetchone()[0] == len(backup["capsules"]), \
            "failed import must not wipe the db"
        # a restored backup cannot smuggle in what /api/settings would have refused anyway
        try:
            import_data(conn, {**backup, "settings": [
                *backup["settings"], {"key": "ntfy_url", "value": "file:///etc/passwd"}]})
            raise AssertionError("expected ValueError for a file: notify URL")
        except ValueError:
            pass
        assert conn.execute("SELECT COUNT(*) FROM capsules").fetchone()[0] == len(backup["capsules"]), \
            "failed import must not wipe the db"
        assert import_data(conn, {**backup, "settings": [
            *backup["settings"], {"key": "ntfy_url", "value": "https://ntfy.sh/ok"}]})["ok"]
        conn.execute("DELETE FROM settings WHERE key = 'ntfy_url'")  # the notify block expects no topic
        conn.commit()

        # garbage Content-Length is a 400, not a server-side crash
        h2 = Handler.__new__(Handler)
        codes = []
        h2._send = lambda code, *a, **k: codes.append(code)
        h2.headers = {"Content-Length": "abc"}
        try:
            h2._body()
            raise AssertionError("expected ConnectionError")
        except ConnectionError:
            pass
        assert codes == [400], codes

        # a client-chosen test target must stay on an ntfy host
        assert ntfy_host_ok("https://ntfy.sh/topic") is None
        assert ntfy_host_ok("https://sub.ntfy.sh/topic") is None
        assert ntfy_host_ok("http://localhost:8080/topic") is None
        for bad in ("http://192.168.0.1:443/", "https://evil.example/ntfy.sh", "http://localthost"):
            try:
                ntfy_host_ok(bad)
                raise AssertionError(f"expected ValueError for {bad}")
            except ValueError:
                pass

        # ntfy reminders: nothing without a topic, one push per low-stock / upkeep
        # episode, deduped across checks, re-armed by restocking
        conn.execute("UPDATE capsules SET count = 1 WHERE name = 'Intenso'")
        conn.commit()
        sent = []
        record = lambda url, msg, title="": sent.append(msg)
        notify_check(conn, send=record)
        assert not sent, sent  # no topic configured yet
        conn.execute("INSERT OR REPLACE INTO settings VALUES ('ntfy_url', 'https://ntfy.sh/t')")
        conn.commit()
        notify_check(conn, send=record)
        assert any("Intenso" in m and "1 left" in m for m in sent), sent
        assert sum("is due" in m for m in sent) == 2, sent  # cleaning + descaling
        n = len(sent)
        notify_check(conn, send=record)
        assert len(sent) == n, sent  # no duplicates on re-check
        # upkeep re-arms: marking a task done ends its episode, the next due date pushes again
        log_maintenance(conn, "clean")
        notify_check(conn, send=record)
        assert len(sent) == n, sent[n:]  # done, so nothing is due
        conn.execute("UPDATE brews SET ts = ? WHERE source = 'clean'",
                     ("2000-01-01T00:00:00+00:00",))
        conn.commit()
        notify_check(conn, send=record)
        assert any("Cleaning" in m and "is due" in m for m in sent[n:]), sent[n:]
        conn.execute("UPDATE capsules SET count = 9 WHERE name = 'Intenso'")
        conn.commit()
        notify_check(conn, send=record)  # restock ends the episode
        conn.execute("UPDATE capsules SET count = 1 WHERE name = 'Intenso'")
        conn.commit()
        notify_check(conn, send=record)
        assert any("Intenso" in m for m in sent[n:]), sent  # …and re-arms it
        assert {r["key"] for r in conn.execute("SELECT key FROM settings")} >= {
            "notified_low_vertuo"}, "low-stock episodes must be tracked per line"
        # a line switch keeps the vertuo episode: coming back must not re-announce Intenso
        conn.execute("INSERT OR REPLACE INTO settings VALUES ('machine_line', 'original')")
        notify_check(conn, send=record)
        conn.execute("INSERT OR REPLACE INTO settings VALUES ('machine_line', 'vertuo')")
        n = len(sent)
        notify_check(conn, send=record)
        assert len(sent) == n, sent

        # a brew the detector could not pin to a capsule is pushed once, so the count cannot
        # silently drift; resolving or ignoring it clears the row and with it the episode
        conn.execute("INSERT INTO brews (capsule_id, family, ts, source, delta)"
                     " VALUES (NULL, 'Mug', ?, 'streamdeck', -1)", (now_iso(),))
        notify_check(conn, send=record)
        assert len(sent) == n + 1 and "needs a capsule" in sent[-1], sent[n:]
        notify_check(conn, send=record)
        assert len(sent) == n + 1, sent  # no repeat for the same pending brew
        conn.execute("DELETE FROM brews WHERE capsule_id IS NULL AND delta < 0"
                     " AND source = 'streamdeck'")
        # nothing to choose from = no push: the queue can hold a family this line cannot brew
        # (a pending left over from the other machine), and "which capsule?" would be a dead end
        conn.execute("INSERT INTO brews (capsule_id, family, ts, source, delta)"
                     " VALUES (NULL, 'Ristretto', ?, 'streamdeck', -1)", (now_iso(),))
        n = len(sent)
        notify_check(conn, send=record)
        assert not any("needs a capsule" in m for m in sent[n:]), sent[n:]
        assert "notified_pending" in {r["key"] for r in conn.execute("SELECT key FROM settings")}
        conn.execute("DELETE FROM brews WHERE capsule_id IS NULL AND delta < 0"
                     " AND source = 'streamdeck'")

        # the ntfy topic is a bearer secret: /api/state hands out a mask, a backup keeps the
        # real URL, and a stored URL must not be able to make the server read local files
        conn.execute("INSERT OR REPLACE INTO settings VALUES"
                     " ('ntfy_url', 'https://ntfy.sh/s3cret')")
        conn.commit()
        assert current_state(conn)["machine"]["ntfy_url"] == "https://ntfy.sh/•••"
        exported = {r["key"]: r["value"] for r in export_data(conn)["settings"]}
        assert exported["ntfy_url"] == "https://ntfy.sh/s3cret", exported
        assert mask_ntfy("") == "" and mask_ntfy("https://ntfy.sh") == "https://ntfy.sh"
        assert ntfy_url_ok("https://ntfy.sh/topic") == "https://ntfy.sh/topic"
        assert ntfy_url_ok("http://192.168.70.5:8080/topic")  # self-hosted ntfy stays usable
        for bad in ("file:///etc/passwd", "ftp://ntfy.sh/x", "https://user:pw@ntfy.sh/x", "",
                    "https://ntfy.sh/•••",  # the mask /api/state hands out — never save it back
                    "https://ntfy.sh/my topic"):
            try:
                ntfy_url_ok(bad)
                raise AssertionError(f"expected ValueError for {bad!r}")
            except ValueError:
                pass
        assert ntfy_send("file:///etc/passwd", "x"), "a file: topic must be refused, not read"
        assert ntfy_send("http://127.0.0.1:9/topic", "x"), "a refused connection reports an error"

        # every response carries the anti-framing headers: a click inside an iframe is
        # same-origin, so the Origin guard does not stop a hostile page from overlaying the UI
        h3 = Handler.__new__(Handler)
        sent_headers = []
        h3.send_response = lambda code, *a, **k: None
        h3.send_header = lambda k, v: sent_headers.append((k, v))
        h3.end_headers = lambda: None
        h3.wfile = type("W", (), {"write": lambda self, body: None})()
        h3._send(200, {"ok": True})
        sent_headers = dict(sent_headers)
        assert sent_headers["X-Frame-Options"] == "DENY", sent_headers
        assert sent_headers["X-Content-Type-Options"] == "nosniff", sent_headers
        assert sent_headers["Referrer-Policy"] == "no-referrer", sent_headers
        assert "frame-ancestors 'none'" in sent_headers["Content-Security-Policy"], sent_headers
        assert sent_headers["Cache-Control"] == "no-store", sent_headers  # api JSON: live data
        sent_headers.clear()
        headers2 = []
        h3.send_header = lambda k, v: headers2.append((k, v))
        h3._send(200, b"png", "image/png", cache="public, max-age=3600")
        assert dict(headers2)["Cache-Control"] == "public, max-age=3600"  # /static keeps its own

        # a pre-intensity db gains the column and backfills values from the catalogue
        old = connect(Path(tmp) / "old.db")
        old.executescript("""
            CREATE TABLE capsules (id INTEGER PRIMARY KEY, name TEXT, family TEXT, color TEXT,
                                   image TEXT, count INTEGER, notes TEXT, price REAL, threshold INTEGER);
            CREATE TABLE brews (id INTEGER PRIMARY KEY, capsule_id INTEGER, family TEXT,
                                ts TEXT, source TEXT, delta INTEGER);
        """)
        old.execute("INSERT INTO capsules (name, family, color, image, count, notes, price, threshold)"
                    " VALUES ('Melozio','Mug','#a16730','',5,'',0,2)")
        old.commit()
        migrate(old)
        assert old.execute("SELECT intensity FROM capsules WHERE name='Melozio'").fetchone()[0] == 6
        assert old.execute("SELECT special FROM capsules WHERE name='Melozio'").fetchone()[0] == 0
        # an original-line db gains the column with the line it was
        assert old.execute("SELECT line FROM capsules WHERE name='Melozio'").fetchone()[0] == "vertuo"

        # Original Line: the machine reads no barcode, so a brew arrives without a cup size and
        # is queued for the owner. Families, capsules, picker and identify follow the set line.
        conn.execute("INSERT OR REPLACE INTO settings VALUES ('machine_line', 'original')")
        st = current_state(conn)
        assert st["families"] == ["Ristretto", "Espresso", "Lungo"], st["families"]
        assert [l["key"] for l in st["lines"]] == ["vertuo", "original"], st["lines"]
        assert st["capsules"] and all(c["line"] == "original" for c in st["capsules"])
        # the picker offers this line's missing capsules only — an un-owned Vertuo capsule from the
        # catalogue must not appear next to them
        victim = conn.execute(
            "SELECT name FROM capsules WHERE line='original' ORDER BY name LIMIT 1").fetchone()
        other_line = conn.execute(
            "SELECT name FROM capsules WHERE line='vertuo' ORDER BY name LIMIT 1").fetchone()
        conn.execute("DELETE FROM capsules WHERE name = ?", (victim["name"],))
        conn.execute("DELETE FROM capsules WHERE name = ?", (other_line["name"],))
        assert [k["name"] for k in current_state(conn)["known"]] == [victim["name"]], "picker offered another line"
        # 'Lungo' is this line's long cup — not Vertuo's Gran Lungo, and neither is a Vertuo pod here
        assert normalize_family("Lungo", "original") == "Lungo"
        assert normalize_family("lungo", "vertuo") == "Gran Lungo"
        assert match_capsule(conn, "Melozio", "original") is None
        assert match_capsule(conn, "Melozio", "vertuo")["name"] == "Melozio"
        # "ESPRESSO" is what every pod prints as its cup size, never a capsule name of its own
        assert match_capsule(conn, "Espresso", "original") is None
        assert capsule_names_in(conn, "ESPRESSO 40 ML", line="original") == []
        assert capsule_names_in(conn, "FESTIVE ESPRESSO 40 ML", line="original")[0]["name"] == "Festive Espresso"

        # nothing in stock → unknown, and no pointless banner
        conn.execute("UPDATE capsules SET count = 0 WHERE line = 'original'")
        assert brew_detected(conn, None)["action"] == "unknown"
        first = conn.execute(
            "SELECT id, name FROM capsules WHERE line='original' ORDER BY name LIMIT 1").fetchone()
        conn.execute("UPDATE capsules SET count = 5, color = '#123456' WHERE id = ?", (first["id"],))
        res = brew_detected(conn, None)
        assert res["action"] == "pending" and res["family"] is None, res
        assert res["candidates"] == [first["name"]], res
        assert current_state(conn)["pending"][-1]["family"] is None
        resolve_pending(conn, first["id"])
        assert conn.execute("SELECT count FROM capsules WHERE id=?", (first["id"],)).fetchone()[0] == 4

        # a family this line does not have (a Vertuo cup size) is queued, not out-of-stock
        res = brew_detected(conn, "Gran Lungo")
        assert res["action"] == "pending" and res["family"] is None, res
        dismiss_pending(conn, current_state(conn)["pending"][-1]["id"])
        # identify only ever proposes capsules of the machine's line
        ranked = identify(conn, "#123456")
        assert ranked["line"] == "original" and ranked["candidates"][0]["id"] == first["id"], ranked

        # a new capsule is stamped with the line in use, so it stays visible
        h = Handler.__new__(Handler)  # only the db half of the request handler is under test
        h._send = lambda *a, **k: None
        h._upsert_capsule(conn, {"name": "Test Kapsel", "family": "Lungo", "count": 1})
        assert conn.execute("SELECT line FROM capsules WHERE name='Test Kapsel'").fetchone()[0] \
            == "original"
        # an edit that changes nothing is a normal save, not a missing capsule
        tid = conn.execute("SELECT id FROM capsules WHERE name='Test Kapsel'").fetchone()[0]
        h._upsert_capsule(conn, {"id": tid, "name": "Test Kapsel", "family": "Lungo", "count": 1})
        # an id that does not exist must not answer "ok" while changing nothing
        try:
            h._upsert_capsule(conn, {"id": 99999, "name": "Ghost", "family": "Mug"})
            raise AssertionError("expected ValueError for an unknown capsule id")
        except ValueError:
            pass

        # scanner catalogue: the diff is sku-first (store renames stay known), the hint is
        # line-scoped, and the picker carries the remote entries
        local = [{"name": "Arpeggio", "sku": "100", "line": "original", "family": "Espresso"}]
        merged, new = merge_catalogue(local, [
            {"name": "Arpeggio", "sku": "100", "line": "original", "family": "Espresso"},
            {"name": "Arpeggio Extra", "sku": "100", "line": "original", "family": "Espresso"},
            {"name": "Fresh Pod", "sku": "200", "line": "vertuo", "family": "mug"},
            {"name": "Fresh Pod", "sku": "200", "line": "vertuo", "family": "Mug"},
            {"name": "Gone Pod", "sku": "300", "line": "original", "family": "Espresso", "available": False},
            {"name": "Arpeggio", "line": "original", "family": "lungo"},
        ])
        assert [e["name"] for e in merged] == ["Arpeggio", "Fresh Pod"], merged
        assert [e["name"] for e in new] == ["Fresh Pod"] and new[0]["sku"] == "200"
        # the two systems share capsule names: a same-name capsule of the other line is new
        _m, new2 = merge_catalogue(
            [{"name": "Colombia", "sku": "1", "line": "vertuo", "family": "Mug"}],
            [{"name": "Colombia", "sku": "2", "line": "original", "family": "Espresso"}])
        assert [e["name"] for e in new2] == ["Colombia"] and new2[0]["sku"] == "2", new2
        assert new[0]["family"] == "Mug" and new[0]["line"] == "vertuo"  # normalised for the picker
        # the catalogue is scraped JSON: a field of the wrong type is dropped, not crashed on
        assert [e["name"] for e in sanitise_entries({"capsules": [
            {"sku": 5, "name": "Typed Sku"}, {"name": 3}, [], "junk",
            {"sku": "9"}, {"name": "A", "sku": "10"}]})] == ["Typed Sku", "", "A"]
        assert sanitise_entries([]) == [] and sanitise_entries(None) == []
        # a list as `line` is unhashable in valid_line — must be a usable entry, not a crash
        assert merge_catalogue([], sanitise_entries({"capsules": [
            {"name": "Bad Line", "sku": "11", "line": []}]}))[1][0]["line"] == "vertuo"

        _scanner_entries[:] = [
            {"name": "Vertuo New", "sku": "v1", "line": "vertuo", "family": "Mug"},
            {"name": "Original New", "sku": "o1", "line": "original", "family": "lungo"},
        ]
        st = current_state(conn)
        assert [c["name"] for c in st["new_capsules"]] == ["Original New"], st["new_capsules"]
        assert "Original New" in [k["name"] for k in st["known"]]
        # a dead host keeps the last good data and raises nothing
        global SCANNER_URL
        old_url, SCANNER_URL = SCANNER_URL, "http://127.0.0.1:9/"
        assert refresh_scanner()[0]["name"] == "Vertuo New"

        # ... and so does an empty or malformed pull (no stub would silently wipe the banner)
        class _FakeResp:
            def read(self, size=-1): return b'{"capsules": []}'
            def __enter__(self): return self
            def __exit__(self, *exc): return False
        real_urlopen = urllib.request.urlopen
        urllib.request.urlopen = lambda *a, **k: _FakeResp()
        try:
            assert [e["name"] for e in refresh_scanner()] == ["Vertuo New", "Original New"]
        finally:
            urllib.request.urlopen = real_urlopen
            # restore only here: CATALOGUE_URL="" (an offline install) would otherwise
            # make every fetch below return [] and fail this gate
            SCANNER_URL = old_url

        # price watch: the store's current price reaches /api/state on a sku match of the
        # machine's line — but only when it moved away from the price the owner paid
        _scanner_entries[:] = [
            {"name": "Melozio", "sku": "7005.20", "line": "vertuo", "family": "Mug", "price": "3.99"},
            {"name": "Other Line Deal", "sku": "o0", "line": "original", "family": "Lungo", "price": "9.99"},
        ]
        conn.execute("INSERT OR REPLACE INTO settings VALUES ('machine_line', 'vertuo')")
        conn.execute("UPDATE capsules SET price = 0.5 WHERE name = 'Melozio'")
        conn.commit()
        by_name = {c["name"]: c for c in current_state(conn)["capsules"]}
        assert by_name["Melozio"]["store_price"] == 3.99, by_name["Melozio"]
        conn.execute("UPDATE capsules SET price = 3.99 WHERE name = 'Melozio'")
        conn.commit()
        by_name = {c["name"]: c for c in current_state(conn)["capsules"]}
        assert "store_price" not in by_name["Melozio"], by_name["Melozio"]
        # a row the scanner could not confirm (it keeps the last price, marked unavailable) has
        # no trustworthy price: a stale quote must not become a "the store now charges X" badge
        _scanner_entries[:] = [
            {"name": "Melozio", "sku": "7005.20", "line": "vertuo", "family": "Mug",
             "price": "3.99", "available": False},
        ]
        conn.execute("UPDATE capsules SET price = 0.5 WHERE name = 'Melozio'")
        conn.commit()
        by_name = {c["name"]: c for c in current_state(conn)["capsules"]}
        assert "store_price" not in by_name["Melozio"], by_name["Melozio"]

        # new-capsule push: the first ever check silently baselines the current store diff
        # (an upgraded install must not announce the whole shelf), then each genuinely new
        # capsule of the machine's line is announced once — no repeats, other line stays out
        conn.execute("DELETE FROM settings WHERE key = 'notified_new'")
        sent = []
        record_new = lambda url, msg, title="": sent.append(msg)
        notify_new_capsules(conn, entries=[
            {"name": "Vertuo A", "sku": "v1", "line": "vertuo", "family": "Mug"},
            {"name": "Original New", "sku": "o1", "line": "original", "family": "Lungo"},
        ], send=record_new)
        assert not sent, sent  # silent baseline
        # both lines, so a later machine-line switch does not announce the other line's backlog
        assert _parse_keys(get_setting(conn, "notified_new")) == {"o1", "v1"}, \
            get_setting(conn, "notified_new")
        # the stored form is JSON (a name may hold a comma); an upgraded install still has
        # the old comma-joined value and must keep reading it
        assert _parse_keys('["name:vanilla, limited"]') == {"name:vanilla, limited"}
        assert _parse_keys("o1,v1") == {"o1", "v1"}
        # a comma in a sku-less name must survive the stored form, or it re-pushes every pull
        comma = [{"name": "Vanilla, Limited", "sku": "", "line": "vertuo", "family": "Mug"}]
        notify_new_capsules(conn, entries=comma, send=record_new)
        assert len(sent) == 1 and "Vanilla, Limited" in sent[0], sent
        notify_new_capsules(conn, entries=comma, send=record_new)
        assert len(sent) == 1, sent  # no repeat
        conn.execute("DELETE FROM settings WHERE key = 'notified_new'")
        notify_new_capsules(conn, entries=[  # the baseline the line-switch check below expects
            {"name": "Vertuo A", "sku": "v1", "line": "vertuo", "family": "Mug"},
            {"name": "Original New", "sku": "o1", "line": "original", "family": "Lungo"},
        ], send=record_new)
        assert len(sent) == 1, sent
        conn.execute("INSERT OR REPLACE INTO settings VALUES ('machine_line', 'original')")
        n = len(sent)
        notify_new_capsules(conn, entries=[{"name": "Original New", "sku": "o1",
                                            "line": "original", "family": "Lungo"}],
                            send=record_new)
        assert len(sent) == n, sent
        conn.execute("INSERT OR REPLACE INTO settings VALUES ('machine_line', 'vertuo')")
        pull2 = [{"name": "Vertuo B", "sku": "v2", "line": "vertuo", "family": "Mug"},
                 {"name": "Original B", "sku": "o2", "line": "original", "family": "Lungo"}]
        n = len(sent)
        notify_new_capsules(conn, entries=pull2, send=record_new)
        assert len(sent) == n + 1 and "Vertuo B" in sent[-1] and "Original B" not in sent[-1], sent
        n = len(sent)
        notify_new_capsules(conn, entries=pull2, send=record_new)
        assert len(sent) == n, sent  # no repeat for the same capsule
        # what arrived while the other line was in use is announced on the switch (it was
        # never announced before) — only the baseline is silent for both lines
        conn.execute("INSERT OR REPLACE INTO settings VALUES ('machine_line', 'original')")
        notify_new_capsules(conn, entries=pull2, send=record_new)
        assert len(sent) == n + 1 and all(x in sent[-1] for x in ("Original", "B")), sent
        conn.execute("INSERT OR REPLACE INTO settings VALUES ('machine_line', 'vertuo')")

        _scanner_entries.clear()
        assert current_state(conn)["new_capsules"] == []

        # a name is not an identity across lines: owning Vertuo Colombia must not hide the
        # Original Line Colombia from the picker (it is a separate product with its own sku)
        conn.execute("UPDATE capsules SET count = 1 WHERE name = 'Colombia' AND line = 'vertuo'")
        conn.execute("DELETE FROM capsules WHERE name = 'Colombia' AND line = 'original'")
        conn.execute("INSERT OR REPLACE INTO settings VALUES ('machine_line', 'original')")
        assert "Colombia" in [k["name"] for k in current_state(conn)["known"]], \
            "a same-name capsule of the other line is not owned"
        conn.execute("INSERT OR REPLACE INTO settings VALUES ('machine_line', 'vertuo')")

        # stock integrity: dec() reports what it applied, so a brew logged against an empty
        # capsule logs delta 0 and undoing it cannot credit stock that was never consumed
        conn.execute("INSERT INTO capsules (name, sku, family, color, line, count)"
                     " VALUES ('Empty A', '', 'Mug', '#000000', 'vertuo', 0)")
        empty_a = conn.execute("SELECT id FROM capsules WHERE name='Empty A'").fetchone()[0]
        applied = dec(conn, empty_a, -1)
        assert applied == 0, applied
        bid = log_brew(conn, empty_a, "Mug", "manual", delta=applied)
        conn.commit()
        undo_brew(conn, bid)
        assert conn.execute("SELECT count FROM capsules WHERE id=?", (empty_a,)).fetchone()[0] == 0

        # a pending brew resolved to an empty capsule stores the applied 0 as well
        pend = log_brew(conn, None, "Mug", "manual", line="vertuo")
        resolve_pending(conn, empty_a, pend)
        undo_brew(conn, pend)
        assert conn.execute("SELECT count FROM capsules WHERE id=?", (empty_a,)).fetchone()[0] == 0

        # moving a brew onto an empty capsule and back must not credit it with stock
        conn.execute("INSERT INTO capsules (name, sku, family, color, line, count)"
                     " VALUES ('Empty B', '', 'Mug', '#000000', 'vertuo', 0)")
        empty_b = conn.execute("SELECT id FROM capsules WHERE name='Empty B'").fetchone()[0]
        conn.execute("UPDATE capsules SET count = 2 WHERE id = ?", (empty_a,))
        conn.commit()
        bid = log_brew(conn, empty_a, "Mug", "manual", delta=dec(conn, empty_a, -1))
        conn.commit()
        set_brew_capsule(conn, bid, empty_b)  # nothing can leave B, so the brew turns neutral
        set_brew_capsule(conn, bid, empty_a)  # moving back re-charges one to A, never invents one
        assert conn.execute("SELECT count FROM capsules WHERE id=?", (empty_b,)).fetchone()[0] == 0
        assert conn.execute("SELECT count FROM capsules WHERE id=?", (empty_a,)).fetchone()[0] == 1

        # a delta-0 brew logged against an empty capsule is still one consumed unit when it
        # is corrected: reassigning it to a stocked capsule takes that unit from the target
        empty_bid = log_brew(conn, empty_b, "Mug", "manual", delta=dec(conn, empty_b, -1))
        assert conn.execute("SELECT delta FROM brews WHERE id=?", (empty_bid,)).fetchone()[0] == 0
        conn.execute("UPDATE capsules SET count = 3 WHERE id = ?", (empty_b,))
        conn.commit()
        set_brew_capsule(conn, empty_bid, empty_a)
        assert conn.execute("SELECT count FROM capsules WHERE id=?", (empty_a,)).fetchone()[0] == 0
        assert conn.execute("SELECT count FROM capsules WHERE id=?", (empty_b,)).fetchone()[0] == 3
        assert conn.execute("SELECT delta FROM brews WHERE id=?", (empty_bid,)).fetchone()[0] == -1
        undo_brew(conn, empty_bid)
        assert conn.execute("SELECT count FROM capsules WHERE id=?", (empty_a,)).fetchone()[0] == 1

        # a non-finite price cannot be ingested, and one already stored is repaired on start
        for bad in ('{"price": Infinity}', '{"price": NaN}'):
            try:
                json.loads(bad, parse_constant=_reject_constant)
                raise AssertionError(f"expected ValueError for {bad}")
            except ValueError:
                pass
        h6 = Handler.__new__(Handler)
        h6._send = lambda *a, **k: None
        try:
            h6._upsert_capsule(conn, {"name": "Inf", "family": "Mug", "price": "inf"})
            raise AssertionError("expected ValueError for a string inf price")
        except ValueError:
            pass
        conn.execute("UPDATE capsules SET price = 9e999 WHERE name = 'Fortado'")
        conn.commit()
        migrate(conn)
        assert conn.execute("SELECT price FROM capsules WHERE name='Fortado'").fetchone()[0] == 0
        assert "Infinity" not in json.dumps(current_state(conn))

        # 1e400 parses to inf without a token, so the parse_float hook must reject it before
        # /api/import can store a value migrate() then has to repair (or misses)
        for bad in ('{"price": 1e400}', '{"price": -1e400}'):
            try:
                json.loads(bad, parse_float=_finite_float)
                raise AssertionError(f"expected ValueError for {bad}")
            except ValueError:
                pass
        conn.execute("UPDATE capsules SET count = 9e999, price = -9e999 WHERE name = 'Fortado'")
        conn.execute("UPDATE brews SET delta = 9e999 WHERE id = (SELECT MAX(id) FROM brews)")
        conn.commit()
        migrate(conn)
        assert "Infinity" not in json.dumps(current_state(conn))

        # a zone-less timestamp from a hand-edited/foreign backup must not take /api/state down
        conn.execute("INSERT INTO brews (capsule_id, family, ts, source, delta, line)"
                     " VALUES (NULL, 'Cleaning', '2000-01-01T00:00:00', 'clean', 0, 'vertuo')")
        conn.commit()
        assert any(m["task"] == "clean" and m["due"] for m in maintenance_state(conn))

        # a restore writes row values straight into SQLite, whose numeric affinity turns the
        # string "9e999" into REAL inf behind the JSON hooks' back — the import must repair too,
        # and a huge interval must not make timedelta() raise inside maintenance_state (the db is
        # replaced, so this runs last)
        import_data(conn, {"format": "nespresso-stats-backup",
                           "capsules": [{"name": "Sneaky", "family": "Mug", "line": "vertuo",
                                         "price": "9e999", "count": "9e999"}],
                           "brews": [],
                           "settings": [{"key": "machine_line", "value": "vertuo"},
                                        {"key": "clean_days", "value": "9" * 28}]})
        assert "Infinity" not in json.dumps(current_state(conn))
        assert interval_days(conn, "clean", 10) == 36500
        assert maintenance_state(conn)  # a huge interval must not raise OverflowError

        # ---- P2 hardening: a fresh db so the asserts above stay untouched
        c2 = connect(Path(tmp) / "p2.db")
        init_db(c2, CATALOG)
        # two stocked capsules of different cup sizes (a fresh seed ships every count at 0)
        cap = c2.execute("SELECT id, family FROM capsules WHERE line='vertuo' AND family='Mug'"
                         " ORDER BY name LIMIT 1").fetchone()
        other = c2.execute("SELECT id, family FROM capsules WHERE line='vertuo'"
                           " AND family NOT IN ('Mug', '') ORDER BY name LIMIT 1").fetchone()
        c2.execute("UPDATE capsules SET count = 5 WHERE id IN (?, ?)", (cap["id"], other["id"]))
        c2.commit()

        # a maintenance event is not a brew: it cannot be undone (dismiss already refused)
        log_maintenance(c2, "clean")
        mrow = c2.execute("SELECT id FROM brews WHERE source='clean'").fetchone()[0]
        try:
            undo_brew(c2, mrow)
            raise AssertionError("a maintenance event must not be undoable")
        except ValueError:
            pass
        assert c2.execute("SELECT 1 FROM brews WHERE id=?", (mrow,)).fetchone()

        # a brew that merely carries source 'clean' is not upkeep; only a capsule-less delta-0
        # event counts, or any caller could reset the reminder by logging a brew
        c2.execute("DELETE FROM brews WHERE source='clean'")
        log_brew(c2, cap["id"], cap["family"], "clean", delta=-1)
        c2.commit()
        assert "clean" in [m["task"] for m in maintenance_state(c2) if m["due"]]

        # resolving without a brew_id prefers the capsule's own family, but still accepts a
        # familyless pending (the Original Line reads no cup size)
        pend_mug = log_brew(c2, None, cap["family"], "manual")
        pend_other = log_brew(c2, None, other["family"], "manual")
        c2.commit()
        resolve_pending(c2, other["id"])
        assert c2.execute("SELECT capsule_id FROM brews WHERE id=?",
                          (pend_other,)).fetchone()[0] == other["id"]
        assert c2.execute("SELECT capsule_id FROM brews WHERE id=?",
                          (pend_mug,)).fetchone()[0] is None

        # a logged brew on the other machine line's capsule is refused and changes nothing
        # (a plain count adjust without logging stays allowed: it touches no brew history)
        h8 = Handler.__new__(Handler)
        h8._send = lambda *a, **k: None
        ol = c2.execute("SELECT id FROM capsules WHERE line='original' ORDER BY name"
                        " LIMIT 1").fetchone()[0]
        c2.execute("UPDATE capsules SET count = 2 WHERE id = ?", (ol,))
        c2.commit()
        brews_before = c2.execute("SELECT COUNT(*) FROM brews").fetchone()[0]
        try:
            h8._brew(c2, {"capsule_id": ol, "log": True})
            raise AssertionError("expected a cross-line logged brew to be refused")
        except ValueError:
            pass
        c2.rollback()
        assert c2.execute("SELECT count FROM capsules WHERE id=?", (ol,)).fetchone()[0] == 2
        assert c2.execute("SELECT COUNT(*) FROM brews").fetchone()[0] == brews_before
        h8._brew(c2, {"capsule_id": ol, "delta": 1, "source": ["junk"]})  # non-logged adjust still works
        assert c2.execute("SELECT count FROM capsules WHERE id=?", (ol,)).fetchone()[0] == 3

        # a sleeve restock adds a whole sleeve on top of the current stock, is logged as a
        # restock (not a brew) and undoes exactly what it added
        c2.execute("UPDATE capsules SET count = 5 WHERE id = ?", (cap["id"],))
        c2.commit()
        h8._brew(c2, {"capsule_id": cap["id"], "delta": 10, "log": True, "source": "restock"})
        assert c2.execute("SELECT count FROM capsules WHERE id=?", (cap["id"],)).fetchone()[0] == 15
        restock_row = c2.execute("SELECT id, delta, source FROM brews ORDER BY id DESC LIMIT 1").fetchone()
        assert restock_row["delta"] == 10 and restock_row["source"] == "restock", dict(restock_row)
        # part of the sleeve is used up; undoing the restock must not drive the count negative
        c2.execute("UPDATE capsules SET count = count - 3 WHERE id = ?", (cap["id"],))
        c2.commit()
        assert c2.execute("SELECT count FROM capsules WHERE id=?", (cap["id"],)).fetchone()[0] == 12
        undo_brew(c2, restock_row["id"])
        assert c2.execute("SELECT count FROM capsules WHERE id=?", (cap["id"],)).fetchone()[0] == 2

        # a client-chosen source from MAINTENANCE is neutralised into the endpoint's default:
        # the row must not pose as upkeep (it would render without undo and refuse reassigning);
        # only log_maintenance() may write such a source, so no new one may appear here
        upkeep = c2.execute("SELECT COUNT(*) FROM brews WHERE source IN ('clean','descale')").fetchone()[0]
        assert brew_detected(c2, cap["family"], "clean")["action"] == "decremented"
        h8._brew(c2, {"capsule_id": cap["id"], "log": True, "source": "descale"})
        assert c2.execute("SELECT COUNT(*) FROM brews WHERE source IN ('clean','descale')").fetchone()[0] == upkeep

        # dragging on one line keeps the other line's saved order
        v = [r[0] for r in c2.execute("SELECT id FROM capsules WHERE line='vertuo' ORDER BY id")]
        o = [r[0] for r in c2.execute("SELECT id FROM capsules WHERE line='original' ORDER BY id")]
        set_capsule_order(c2, [o[0], o[1]])     # the user orders the Original line first
        set_capsule_order(c2, [v[1], v[0]])     # then drags on Vertuo (only those ids are sent)
        order = get_setting(c2, "capsule_order").split(",")
        assert order[:2] == [str(v[1]), str(v[0])], order
        assert {str(o[0]), str(o[1])} <= set(order), order

        # one capsule listed under two skus must not reach the picker twice
        _, remote_new = merge_catalogue([], [
            {"name": "Same", "sku": "s1", "line": "vertuo", "family": "Mug"},
            {"name": "Same", "sku": "s2", "line": "vertuo", "family": "Mug"}])
        assert len(remote_new) == 1, remote_new

        # episodes are committed before the push: a stalled ntfy host must not hold the write
        # lock a concurrent brew waits for (a second connection can read them inside send())
        c2.execute("INSERT OR REPLACE INTO settings VALUES ('ntfy_url', 'https://ntfy.sh/t')")
        c2.execute("DELETE FROM settings WHERE key LIKE 'notified_%'")
        c2.execute("UPDATE capsules SET count = 1, threshold = 2 WHERE id = ?", (cap["id"],))
        c2.commit()
        visible = []

        def spy(url, msg, title=""):
            other_conn = connect(Path(tmp) / "p2.db")
            visible.append(bool(other_conn.execute(
                "SELECT 1 FROM settings WHERE key LIKE 'notified_%'").fetchone()))
            other_conn.close()
            return None

        notify_check(c2, send=spy)
        assert visible and all(visible), visible

        # the rename is line-scoped: a Vertuo 'Colombia' must not block the Original row
        c3 = connect(Path(tmp) / "p3.db")
        init_db(c3, CATALOG)
        c3.execute("DELETE FROM capsules")
        c3.execute("INSERT INTO capsules (name, sku, family, color, line, count)"
                   " VALUES ('Colombia', '', 'Mug', '#000000', 'vertuo', 1)")
        c3.execute("INSERT INTO capsules (name, sku, family, color, line, count)"
                   " VALUES ('Master Origins Colombia', '', 'Espresso', '#000000', 'original', 1)")
        backfill_skus(c3)
        renamed = c3.execute("SELECT name, sku FROM capsules WHERE line='original'").fetchone()
        assert renamed["name"] == "Colombia" and renamed["sku"] == "7929.20", dict(renamed)

        # a failed restore must roll back completely: the sku backfill runs inside its
        # transaction, so it must not commit on its own
        c4 = connect(Path(tmp) / "p4.db")
        init_db(c4, CATALOG)
        before = c4.execute("SELECT COUNT(*) FROM capsules").fetchone()[0]
        try:
            import_data(c4, {"format": "nespresso-stats-backup",
                             "capsules": [{"name": "Only", "family": "Mug", "line": "vertuo",
                                           "sku": "", "count": 1}],
                             "brews": [],
                             "settings": [{"key": "bad", "value": None}]})
            raise AssertionError("expected the restore to fail")
        except sqlite3.IntegrityError:
            pass
        assert c4.execute("SELECT COUNT(*) FROM capsules").fetchone()[0] == before

        # a crafted backup can put junk into a numeric column: repair it, so undo cannot raise
        weird = c4.execute(
            "INSERT INTO brews (capsule_id, family, ts, source, delta, line) VALUES"
            " ((SELECT id FROM capsules LIMIT 1), 'Mug', '2025-01-01T00:00:00+00:00',"
            " 'manual', 'abc', 'vertuo')").lastrowid
        c4.commit()
        assert c4.execute("SELECT typeof(delta) FROM brews WHERE id=?", (weird,)).fetchone()[0] == "text"
        repair_nonfinite(c4)
        assert c4.execute("SELECT delta FROM brews WHERE id=?", (weird,)).fetchone()[0] == 0
        undo_brew(c4, weird)  # the repaired row is undoable instead of dropping the request

        # a non-string sku is coerced, not an AttributeError out of the handler
        h9 = Handler.__new__(Handler)
        h9._send = lambda *a, **k: None
        h9._upsert_capsule(c4, {"name": "SkuNum", "family": "Mug", "sku": 5})
        assert c4.execute("SELECT sku FROM capsules WHERE name='SkuNum'").fetchone()[0] == "5"

        # the only filesystem route and the request-size/transfer guards
        h7 = Handler.__new__(Handler)
        codes = []
        h7._send = lambda code, *a, **k: codes.append(code)
        h7._serve_static("/static/../server.py")
        assert codes == [403], codes
        h7._serve_static("/static/capsules/melozio.png")
        assert codes[-1] == 200, codes
        h7.rfile = type("R", (), {"read": lambda self, n: b""})()
        h7.headers = {"Content-Length": str(10 * 1024 * 1024 + 1)}
        try:
            h7._body()
            raise AssertionError("expected ConnectionError for an oversized body")
        except ConnectionError:
            pass
        assert codes[-1] == 413, codes
        h7.headers = {"Transfer-Encoding": "chunked"}
        try:
            h7._body()
            raise AssertionError("expected ConnectionError for a chunked body")
        except ConnectionError:
            pass
        assert codes[-1] == 400, codes
        # a redirecting topic URL must not bounce the server to another host
        assert _NoRedirect().redirect_request(None, None, 302, "", {}, "http://x/") is None

        # a sqlite failure on a GET route answers 503 JSON instead of dropping the connection
        h10 = Handler.__new__(Handler)
        sent = []
        h10._send = lambda code, body=None, *a, **k: sent.append((code, body))
        h10._api_gatekeeper = lambda: True
        h10._conn = lambda: (_ for _ in ()).throw(RuntimeError("db down"))
        h10.path = "/api/state"
        try:
            h10.do_GET()
            raise AssertionError("a non-sqlite error must not be swallowed as a 503")
        except RuntimeError:
            pass
        h10._conn = lambda: (_ for _ in ()).throw(
            sqlite3.OperationalError("database is locked"))
        h10.do_GET()
        assert sent[-1][0] == 503 and isinstance(sent[-1][1], dict) \
            and "locked" in sent[-1][1]["error"], sent[-1]

    # A palette lives in three places: the CSS block, the picker option and a theme.* string.
    # A half-added one renders an unstyled dashboard, so the three must agree.
    html = INDEX.read_text()
    palettes = set(re.findall(r'html\[data-theme="([\w-]+)"\]', html))
    options = set(re.findall(r'<option value="([\w-]+)" data-i18n="theme\.', html)) - {"auto"}
    assert options == palettes and palettes, (sorted(options), sorted(palettes))
    for path in sorted((ROOT / "static" / "i18n").glob("*.json")):
        strings = json.loads(path.read_text())["strings"]
        assert {f"theme.{p}" for p in palettes} <= set(strings), path.name
    print("selftest ok")


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def server_bind(self):
        # HTTPServer.server_bind calls socket.getfqdn() for the server name, which does a
        # reverse-DNS lookup and can hang for minutes on machines without working DNS.
        TCPServer.server_bind(self)
        self.server_name = HOST
        self.server_port = self.server_address[1]


def main() -> None:
    if "--selftest" in sys.argv:
        selftest()
        return
    conn = connect()
    init_db(conn)
    notify_async()  # catch up on reminders that came due while the server was down
    if SCANNER_URL:
        threading.Thread(target=scanner_daemon, daemon=True).start()
    server = Server((HOST, PORT), Handler)
    print(f"Nespresso stats → http://{HOST}:{PORT}  (db: {DB_PATH})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
