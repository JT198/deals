"""SQLite storage. One file, WAL mode; the scanner and the web app share it."""
import json
import os
import re
import sqlite3
import time

from .categories import CATEGORIES

DB_PATH = os.environ.get("DEALS_DB", "/opt/deals/data/deals.db")

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS searches (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  query TEXT NOT NULL UNIQUE,
  enabled INTEGER NOT NULL DEFAULT 1,
  category TEXT NOT NULL DEFAULT 'utv4',
  last_run INTEGER                  -- last Facebook run (unix)
);

CREATE TABLE IF NOT EXISTS listings (
  id TEXT PRIMARY KEY,              -- "<source>:<ext_id>"
  source TEXT NOT NULL,             -- facebook | craigslist
  ext_id TEXT NOT NULL,
  url TEXT NOT NULL,
  title TEXT NOT NULL,
  description TEXT,
  price INTEGER,
  first_price INTEGER,              -- price the first time we saw it
  strike_price INTEGER,             -- seller's crossed-out "was" price (FB)
  location TEXT,
  image TEXT,
  seller_type TEXT,                 -- private | dealer | NULL (unknown)
  listed_at INTEGER,                -- unix seconds, from the site
  first_seen INTEGER NOT NULL,
  last_seen INTEGER NOT NULL,
  status TEXT NOT NULL DEFAULT 'active',   -- active | pending | sold | gone
  detail_fetched INTEGER NOT NULL DEFAULT 0,
  last_checked INTEGER,             -- last item-page status check
  -- LLM-parsed
  parsed INTEGER NOT NULL DEFAULT 0,
  relevant INTEGER,                 -- 1 = a complete machine in one of our categories, for sale
  category TEXT,                    -- see categories.py
  year INTEGER, make TEXT, model TEXT, family TEXT, trim TEXT,
  seats INTEGER, hours INTEGER, miles INTEGER, turbo INTEGER, deck_in INTEGER, engine TEXT,
  is_dealer INTEGER, is_new INTEGER, motivated INTEGER, extras TEXT, red_flags TEXT, summary TEXT,
  -- scoring
  expected INTEGER, comps INTEGER, deal_pct REAL, score INTEGER, reasons TEXT,
  alerted_score INTEGER,            -- score at last alert (re-alert on big improvement)
  starred INTEGER NOT NULL DEFAULT 0,
  hidden INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS listings_family ON listings(family, year);
CREATE INDEX IF NOT EXISTS listings_status ON listings(status);


CREATE TABLE IF NOT EXISTS price_history (
  listing_id TEXT NOT NULL, ts INTEGER NOT NULL, price INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS ph_listing ON price_history(listing_id);

-- one row per delivered Telegram alert; cross-post suppression checks the full history
-- one row per day: how well the score predicted what sold (see score.scorecard)
CREATE TABLE IF NOT EXISTS scorecard_log (day TEXT PRIMARY KEY, data TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS alert_log (
  listing_id TEXT NOT NULL, title_key TEXT NOT NULL, price INTEGER, kind TEXT NOT NULL, ts INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS alert_log_key ON alert_log(title_key, price);

CREATE TABLE IF NOT EXISTS geocache (place TEXT PRIMARY KEY, lat REAL, lon REAL);

-- Jon's corrections to what the model read (model, year, use, dealer, red flags, equipment, not-a-machine);
-- re-applied after every re-parse, so a seller's edit can't undo them (db.apply_correction)
CREATE TABLE IF NOT EXISTS corrections (listing_id TEXT PRIMARY KEY, data TEXT NOT NULL, ts INTEGER NOT NULL);

-- Jon's 👍 / 👎 on Telegram alerts (feedback.py): what he calls a deal, for tuning the score
CREATE TABLE IF NOT EXISTS feedback (listing_id TEXT NOT NULL, verdict TEXT NOT NULL, ts INTEGER NOT NULL);
CREATE INDEX IF NOT EXISTS feedback_listing ON feedback(listing_id);

-- why each candidate alerted or didn't (scan._send_alerts); the dashboard's Alert activity panel
CREATE TABLE IF NOT EXISTS alert_activity (
  ts INTEGER NOT NULL, listing_id TEXT NOT NULL, outcome TEXT NOT NULL, reason TEXT
);
CREATE INDEX IF NOT EXISTS alert_activity_ts ON alert_activity(ts);

-- one row per Facebook page load, any lane: the shared hourly budget (scan.fb_budget) reads it
CREATE TABLE IF NOT EXISTS fb_loads (ts INTEGER NOT NULL);
-- searches run from neighbouring cities, to reach the 100-150 mile ring (scan.ring_due)
CREATE TABLE IF NOT EXISTS ring_runs (location TEXT NOT NULL, query TEXT NOT NULL, last_run INTEGER, PRIMARY KEY (location, query));
CREATE INDEX IF NOT EXISTS fb_loads_ts ON fb_loads(ts);

-- the deep sweep's work list: one row per (search, asking-price band) per round (see sweep.py)
CREATE TABLE IF NOT EXISTS sweep_queue (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  round INTEGER NOT NULL, query TEXT NOT NULL, category TEXT NOT NULL,
  lo INTEGER NOT NULL, hi INTEGER NOT NULL,
  state TEXT NOT NULL DEFAULT 'todo',      -- todo | done | split (came back full; replaced by two halves)
  found INTEGER, new INTEGER, ts INTEGER
);
CREATE INDEX IF NOT EXISTS sweep_state ON sweep_queue(round, state);

CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  started INTEGER, finished INTEGER, source TEXT, found INTEGER, new INTEGER,
  alerts INTEGER, errors TEXT
);
"""

def _default_rule(cat: str) -> dict:
    """See buybox.py. New installs alert on everything; Jon's own box is set in Setup."""
    return {"enabled": True, "fresh": cat in ("utv4", "mower", "trailer"), "digest": True, "models": [],
            "max_price": "", "min_year": "", "max_miles": "", "max_hours": "", "within_mi": "", "min_score": "", "min_usd": ""}


DEFAULT_SETTINGS = {
    "home_label": "Plymouth, MN 55446",
    "home_zip": "55446",
    "home_lat": "45.0400",
    "home_lon": "-93.4900",
    "radius_mi": "100",
    "feed_max_mi": "250",          # the dashboard leaves out listings farther than this (0 = no limit); comps keep them
    "fb_location": "plymouth-mn",  # FB marketplace city slug; radius is applied around it
    "fb_proxy": "",                # http://user:pass@host:port - a VPN provider's proxy, used for Facebook only
    "fb_route": "auto",            # home | proxy | auto (home first, proxy while home is blocked)
    "alert_threshold": "75",
    "alert_private_only": "1",
    "max_price": "",
    "min_year": "",
    "active_hours": "6-23",        # local hours the scanner runs
    # per category: {"utv4": {"enabled": true, "max_price": "", "min_year": ""}, ...}
    "alert_rules": json.dumps({c: _default_rule(c) for c in CATEGORIES}),
    "tow_capacity_lb": "12700",    # Jon's 2024 F-150 PowerBoost (max rating; see door-jamb sticker)
    "fresh_window_min": "120",     # "just listed" = posted within this many minutes
    "fresh_min_score": "50",       # ...and not overpriced / not red-flagged
    "alert_min_pct": "0",          # deal alerts also need at least this % under typical (or sold) price...
    "alert_min_usd": "0",          # ...and at least this many dollars of savings (a flip needs margin)
    "alert_max_age_days": "7",
    # Facebook ignores the radius when logged out: a search shows listings near the city in its address (11/21:
    # 150 mi returned the same 24 listings as 100 mi). These cities ring the home area, so searching from them
    # reaches listings 100-150 miles out - more than half of the 4-seat buy box's new listings.
    "fb_ring": "duluth,brainerd-mn,alexandria-mn,willmar-mn,marshall-mn,mankato,rochester-mn,eau-claire-wi,hayward-wi",     # instant alerts only for listings posted (or price-cut) this recently; 0 = any age
    "seed_version": "1",
}

SEED_VERSION = 9   # bump when categories.py gains default searches

def connect(shared: bool = False) -> sqlite3.Connection:
    """shared=True: the connection may be closed from another thread (the dashboard cleans up after each request)."""
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=30, check_same_thread=not shared)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=30000")
    # big sorts stay in memory: the services run with a read-only system (11/12), and the dashboard had no
    # writable temp directory, so "Why $X?" failed with "disk I/O error" whenever it had to rebuild the comps
    con.execute("PRAGMA temp_store=MEMORY")
    return con


def _add_columns(con, table, cols: dict):
    have = {r["name"] for r in con.execute(f"PRAGMA table_info({table})")}
    for name, decl in cols.items():
        if name not in have:
            con.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")


def init() -> None:
    con = connect()
    con.executescript(SCHEMA)
    _add_columns(con, "listings", {"is_new": "INTEGER", "category": "TEXT",
                                   "deck_in": "INTEGER", "engine": "TEXT"})
    _add_columns(con, "searches", {"category": "TEXT NOT NULL DEFAULT 'utv4'", "last_run": "INTEGER",
                                   "quick": "INTEGER NOT NULL DEFAULT 0"})
    _add_columns(con, "listings", {
        "fresh_alerted": "INTEGER", "detail_misses": "INTEGER NOT NULL DEFAULT 0",
        "alerted_price": "INTEGER",                              # price when the last alert went out
        "expected_base": "INTEGER", "usage_note": "TEXT",        # typical before any adjustment; adjustment notes
        "expected_pre": "INTEGER",                               # typical before equipment (learns equipment worth)
        "lat": "REAL", "lon": "REAL",                            # map pin from the posting page (Craigslist)
        "usage_doubt": "TEXT",                                   # why the stated miles/hours can't be trusted (usage.py)
        "equipment": "TEXT",                                     # detected cab / heat / A-C / plow / trailer
        "offer_open": "INTEGER", "offer_aim": "INTEGER", "offer_walk": "INTEGER", "offer_notes": "TEXT",
        "offer_rough": "INTEGER",                                # offer from asking price only (few comps / new)
        "watch_price": "INTEGER", "watch_status": "TEXT",        # starred: last state Jon was told about
        "ended_at": "INTEGER", "end_price": "INTEGER",           # when it went sold/gone, and its last asking price
        "seen_active": "INTEGER NOT NULL DEFAULT 1",             # was ever seen for sale (sold-pull rows never were)
        "user_gone": "INTEGER NOT NULL DEFAULT 0",               # Jon pressed Gone: searches don't resurrect it
        "parse_attempts": "INTEGER NOT NULL DEFAULT 0",
        "notes": "TEXT",                                         # Jon's / Alex's own note on a listing (shared)
        "backlog": "INTEGER NOT NULL DEFAULT 0",                 # old listing dug up by the first deep sweep: no alert
        "title_only": "INTEGER NOT NULL DEFAULT 0",              # parsed without its page (re-read when there is time)
        "img_file": "TEXT",                                      # our copy of the photo in data/img (images.py)
        "stage": "TEXT", "stage_ts": "INTEGER",                  # buying workflow: contacted | viewing | offer | purchased | passed
        "new_price": "INTEGER", "new_comps": "INTEGER",          # what new ones list for at dealers (trailers)
        "expected_sold": "INTEGER", "sold_comps": "INTEGER",     # "typically sells around" and what it's based on
        "sold_basis": "TEXT",                                    # 'sold' = sold listings of this family, 'est' = category ratio
        # trailers
        "trailer_type": "TEXT", "len_ft": "REAL", "width_ft": "REAL", "height_ft": "REAL",
        "axles": "INTEGER", "gvwr_lb": "INTEGER", "brakes": "INTEGER", "utv_fit": "TEXT",
        # jet skis / snowmobiles
        "units": "INTEGER",                                      # machines the one price buys (a pair of skis = 2)
        "track_in": "INTEGER", "cc": "INTEGER",                  # sled track length; engine displacement
        "flag_level": "INTEGER",                                 # worst red flag: 0 none / noise, 1 note, 2 problem (flags.py)
        "cut_at": "INTEGER",                                     # when the seller last cut the price by 3%+
    })
    con.execute("CREATE INDEX IF NOT EXISTS listings_category ON listings(category)")
    _add_columns(con, "fb_loads", {"lane": "TEXT"})          # which scan lane loaded the page (per-lane allowances)
    # 11/21: a "pending" Facebook listing that was then deleted was never marked gone (record_miss only handled
    # "active"): 18 of them were re-tried every scan - one had failed 532 times - and still showed as Pending
    con.execute("""UPDATE listings SET status = 'gone', last_checked = COALESCE(last_checked, last_seen)
                   WHERE source = 'facebook' AND status = 'pending' AND detail_misses >= 3""")
    if con.execute("SELECT COUNT(*) FROM alert_log").fetchone()[0] == 0:
        # seed history from listings alerted before the log existed
        for r in con.execute("""SELECT id, title, COALESCE(alerted_price, price) p, first_seen FROM listings
                                WHERE alerted_score IS NOT NULL OR fresh_alerted = 1""").fetchall():
            con.execute("INSERT INTO alert_log VALUES (?, ?, ?, 'seed', ?)", (r["id"], title_key(r["title"]), r["p"], r["first_seen"]))
    for k, v in DEFAULT_SETTINGS.items():
        con.execute("INSERT OR IGNORE INTO settings(key, value) VALUES (?, ?)", (k, v))
    for old in ("fb_backoff_until", "fb_backoff_level"):      # pre-route keys -> the home route
        row = con.execute("SELECT value FROM settings WHERE key = ?", (old,)).fetchone()
        if row:
            con.execute("INSERT OR REPLACE INTO settings(key, value) VALUES (?, ?)", (old + ":home", row[0]))
            con.execute("DELETE FROM settings WHERE key = ?", (old,))
    seeded = int(con.execute("SELECT value FROM settings WHERE key='seed_version'").fetchone()[0])
    if seeded < SEED_VERSION or con.execute("SELECT COUNT(*) FROM searches").fetchone()[0] == 0:
        for cat, c in CATEGORIES.items():
            for q in c["searches"] + c.get("quick", []):
                con.execute("INSERT OR IGNORE INTO searches(query, category) VALUES (?, ?)", (q, cat))
            if seeded < 7:      # 11/16: the fast lane is exactly the categories' quick lists (the buy box)
                con.execute("UPDATE searches SET quick = 0 WHERE category = ?", (cat,))
            if seeded < 9 and cat == "trailer":   # 11/27: trailer fast lane trimmed to its quick list (11 -> 4)
                con.execute(f"UPDATE searches SET quick = 0 WHERE category = 'trailer' AND query NOT IN "
                            f"({','.join('?' * len(c['quick']))})", c["quick"])
            for q in c.get("quick", []):
                con.execute("UPDATE searches SET quick = 1 WHERE query = ?", (q,))
        con.execute("UPDATE settings SET value = ? WHERE key = 'seed_version'", (str(SEED_VERSION),))
    con.commit()
    con.close()


def prune(con) -> None:
    """Keep the DB from growing forever: old run rows, old alert history, old ended listings (never starred)."""
    cutoff = now() - 90 * 86400
    con.execute("DELETE FROM runs WHERE started < ?", (cutoff,))
    con.execute("DELETE FROM alert_log WHERE ts < ?", (cutoff,))
    con.execute("DELETE FROM alert_activity WHERE ts < ?", (now() - 30 * 86400,))
    old = [r[0] for r in con.execute("""SELECT id FROM listings WHERE status IN ('gone', 'sold') AND starred = 0
                                        AND COALESCE(ended_at, last_seen) < ?""", (now() - 200 * 86400,))]
    if old:
        con.executemany("DELETE FROM price_history WHERE listing_id = ?", [(i,) for i in old])
        con.executemany("DELETE FROM listings WHERE id = ?", [(i,) for i in old])
        from . import images
        images.forget(old)
    con.commit()


def settings(con) -> dict:
    return {r["key"]: r["value"] for r in con.execute("SELECT key, value FROM settings")}


def title_key(title: str | None) -> str:
    """Normalized title for spotting cross-posts ("2014 Arctic Cat 500 HDX!" == "2014 arctic cat 500 hdx")."""
    return re.sub(r"[^a-z0-9]", "", (title or "").lower())


SCAN_CHOICES = (20, 60, 120, 180, 360, 720, 1440)     # minutes; Setup offers these


def search_radius(st: dict, category: str | None) -> int:
    """Miles around home a category's searches cover: the search radius, or farther when the category's buy box
    reaches farther (11/16: the 4-seat box reaches 150 mi but searches covered 100, so listings 100-150 mi out were
    only found by the overnight sweep, 1-4 days late)."""
    radius = int(st.get("radius_mi") or 100)
    rule = alert_rules(st).get(category or "") or {}
    try:
        reach = int(float(rule.get("within_mi") or 0)) if rule.get("enabled") else 0
    except (TypeError, ValueError):
        reach = 0
    return max(radius, min(reach, 300))


def scan_every(st: dict) -> dict:
    """category -> minutes between its Facebook searches (Setup -> Buy box "Scan"). Defaults from categories.py.
    A category at 1440 (daily) also stays out of the fast lane, and the deep sweep does it only at night."""
    try:
        chosen = json.loads(st.get("scan_every") or "{}")
    except ValueError:
        chosen = {}
    return {c: int(chosen.get(c) or cfg_["every_min"]) for c, cfg_ in CATEGORIES.items()}


DAILY = 1440


def trip(st: dict) -> dict | None:
    try:
        t = json.loads(st.get("trip") or "null")
    except ValueError:
        return None
    return t if isinstance(t, dict) else None


HOME_KEYS = ("home_label", "home_zip", "home_lat", "home_lon", "fb_location")


def end_trip_if_due(con, force: bool = False) -> bool:
    """Put the saved home search area back when the trip's return date has passed (or now, if forced)."""
    t = trip(settings(con))
    if not t or (not force and now() < int(t.get("until") or 0)):
        return False
    con.executemany("INSERT OR REPLACE INTO settings(key, value) VALUES (?, ?)",
                    [(k, str(v)) for k, v in (t.get("home") or {}).items() if k in HOME_KEYS])
    con.execute("DELETE FROM settings WHERE key = 'trip'")
    bump_rev(con)
    con.commit()
    return True


def alert_rules(st: dict) -> dict:
    try:
        rules = json.loads(st.get("alert_rules") or "{}")
    except ValueError:
        rules = {}
    for c in CATEGORIES:
        rules.setdefault(c, _default_rule(c))
        for k, v in _default_rule(c).items():
            if k not in ("enabled", "fresh"):
                rules[c].setdefault(k, v)
        rules[c].setdefault("fresh", _default_rule(c)["fresh"])
    return rules


CORRECTABLE = ("family", "year", "miles", "hours", "is_dealer", "red_flags", "equipment", "relevant")
STAGES = ("contacted", "viewing", "offer", "purchased", "passed")


def correction(con, lid: str) -> dict:
    row = con.execute("SELECT data FROM corrections WHERE listing_id = ?", (lid,)).fetchone()
    try:
        return json.loads(row[0]) if row else {}
    except ValueError:
        return {}


def apply_correction(con, lid: str, data: dict | None = None) -> dict:
    """Write Jon's corrections over the model's reading of this ad. Called when he saves one and again
    after every re-parse. Equipment is handled by score.rescore_all (it re-detects, then overlays)."""
    from .categories import FAMILY_CATEGORY
    c = data if data is not None else correction(con, lid)
    sets, vals = [], []
    if "family" in c:
        sets += ["family = ?", "category = ?"]
        vals += [c["family"], FAMILY_CATEGORY.get(c["family"])]
    for k in ("year", "miles", "hours", "is_dealer", "relevant"):
        if k in c:
            sets.append(f"{k} = ?")
            vals.append(c[k])
    if "miles" in c or "hours" in c:
        sets.append("usage_doubt = NULL")      # he gave the real number
    if "red_flags" in c:
        sets.append("red_flags = ?")
        vals.append(json.dumps(c["red_flags"]))
    if "equipment" in c:
        sets.append("equipment = ?")
        vals.append(json.dumps(c["equipment"]))
    if sets:
        con.execute(f"UPDATE listings SET {', '.join(sets)} WHERE id = ?", (*vals, lid))
    return c


def bump_rev(con) -> None:
    """Something the dashboard shows changed (a scan, a rescore, an edit): the cached listings feed
    checks this before answering 304."""
    con.execute("""INSERT INTO settings(key, value) VALUES ('listings_rev', '1')
                   ON CONFLICT(key) DO UPDATE SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT)""")
    con.commit()


def now() -> int:
    return int(time.time())


def row_dict(r: sqlite3.Row) -> dict:
    d = dict(r)
    for k in ("extras", "red_flags", "reasons", "offer_notes"):
        if d.get(k):
            try:
                d[k] = json.loads(d[k])
            except ValueError:
                pass
    return d
