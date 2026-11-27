"""Dashboard + JSON API. uvicorn binds 127.0.0.1:8000 behind nginx.

Requests arriving through the Cloudflare tunnel (CF-Gateway, 10.10.10.5) must
carry a Cloudflare Access identity from ALLOWED_EMAILS; LAN requests are trusted.
"""
import asyncio
import datetime
import gzip
import hashlib
import ipaddress
import math
import json
import re
import time
import os
import subprocess
import sys
import contextvars
import threading
from pathlib import Path

import httpx
from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response

from . import db, geo, images, scan, score, sweep
from . import flags as flaglib
from .sources.facebook import proxy_config
from .categories import CATEGORIES, FAMILY_CATEGORY
from .equipment import APPLIES, TRIM_FEATS
from .parse import OLLAMA_MODEL, OLLAMA_URL

TUNNEL_IPS = set(os.environ.get("TUNNEL_IPS", "10.10.10.5").split(","))
LAN_NETS = [ipaddress.ip_network(n) for n in os.environ.get("LAN_NETS", "10.10.10.0/24,127.0.0.0/8").split(",")]


# Cloudflare Access signs every request it lets through (header Cf-Access-Jwt-Assertion). Until 11/12 the gate
# trusted the plain e-mail header from the tunnel host; now the signature, issuer, expiry (and the app's audience
# tag when CF_ACCESS_AUD is set) are checked and the e-mail is read from the token itself.
# CF_ACCESS_TEAM unset = old behaviour. CF_ACCESS_VERIFY: "log" (default: check + log, never block) or "enforce".
CF_TEAM = os.environ.get("CF_ACCESS_TEAM", "").strip()
CF_AUD = os.environ.get("CF_ACCESS_AUD", "").strip()
CF_MODE = os.environ.get("CF_ACCESS_VERIFY", "log").strip().lower()
_JWKS = None
_ACCESS_LOGGED: dict = {}


def _signing_key(token: str):
    """Cloudflare's public key for this token (keys are cached for an hour and re-fetched on an unknown key id)."""
    global _JWKS
    import jwt
    if _JWKS is None:
        _JWKS = jwt.PyJWKClient(f"https://{CF_TEAM}.cloudflareaccess.com/cdn-cgi/access/certs", cache_keys=True, lifespan=3600)
    return _JWKS.get_signing_key_from_jwt(token).key


def access_email(token: str | None) -> tuple[str | None, str]:
    """-> (e-mail the token proves, "ok") or (None, why not)."""
    if not token:
        return None, "no token"
    try:
        import jwt
        claims = jwt.decode(token, _signing_key(token), algorithms=["RS256"],
                            issuer=f"https://{CF_TEAM}.cloudflareaccess.com", audience=CF_AUD or None,
                            options={"verify_aud": bool(CF_AUD), "require": ["exp", "iss"]})
    except Exception as e:
        return None, f"{type(e).__name__}: {e}"[:120]
    aud = claims.get("aud")
    return (claims.get("email") or "").lower() or None, "ok aud=" + ",".join(aud if isinstance(aud, list) else [str(aud)])


def _access_log(what: str) -> None:
    """One line per distinct outcome per 10 minutes (the page polls every 30 s)."""
    if time.time() - _ACCESS_LOGGED.get(what, 0) > 600:
        _ACCESS_LOGGED[what] = time.time()
        print(f"access-token [{CF_MODE}]: {what}", flush=True)


def _lan(ip: str) -> bool:
    try:
        return any(ipaddress.ip_address(ip) in n for n in LAN_NETS)
    except ValueError:
        return False
ALLOWED = {e.strip().lower() for e in os.environ.get("ALLOWED_EMAILS", "").split(",") if e.strip()}
STATIC = Path(__file__).parent / "static"

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
db.init()

# Every connection a request opens is rolled back and closed when the request ends, however it ends. 11/11: a
# handler raised in the middle of a write; its connection lingered with the transaction open and held SQLite's
# write lock, so every scan lane crashed with "database is locked" until the dashboard was restarted.
_REQUEST_CONS: contextvars.ContextVar = contextvars.ContextVar("request_cons", default=None)


def connect():
    con = db.connect(shared=True)
    cons = _REQUEST_CONS.get()
    if cons is not None:
        cons.append(con)
    return con


def _release(cons) -> None:
    for con in cons:
        try:
            if con.in_transaction:
                con.rollback()
            con.close()
        except Exception:      # already closed, or mid-use by a response still streaming: nothing to release
            pass


@app.middleware("http")
async def gate(request: Request, call_next):
    ip = request.headers.get("x-real-ip") or (request.client.host if request.client else "")
    if ip in TUNNEL_IPS:
        email = (request.headers.get("cf-access-authenticated-user-email") or "").lower()
        if not email or email not in ALLOWED:
            return JSONResponse({"error": "forbidden"}, status_code=403)
        if CF_TEAM:
            proven, why = await asyncio.to_thread(access_email, request.headers.get("cf-access-jwt-assertion"))
            good = proven is not None and proven in ALLOWED and proven == email
            _access_log(("verified, " + why) if good else ("REJECTED: " + (why if proven is None else "token e-mail not allowed / differs from header")))
            if not good and CF_MODE == "enforce":
                return JSONResponse({"error": "forbidden"}, status_code=403)
    elif not _lan(ip):
        return JSONResponse({"error": "forbidden"}, status_code=403)      # default deny, not default allow
    if request.method != "GET" and (request.headers.get("sec-fetch-site") == "cross-site"
                                    or not (request.headers.get("content-type") or "").startswith("application/json")):
        return JSONResponse({"error": "cross-site request"}, status_code=403)      # JSON bodies need a CORS preflight
    cons: list = []
    _REQUEST_CONS.set(cons)
    try:
        resp = await call_next(request)
    finally:
        _release(cons)
    # private data: never kept by Cloudflare; /api/listings may be kept by the browser and revalidated (ETag)
    resp.headers.setdefault("Cache-Control", "no-store")
    resp.headers["X-Robots-Tag"] = "noindex, nofollow"
    return resp


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


def _geo(con):
    st = db.settings(con)
    try:
        hlat, hlon = float(st["home_lat"]), float(st["home_lon"])
    except (TypeError, ValueError):       # a bad Setup entry must not take the whole dashboard down
        hlat, hlon = float(db.DEFAULT_SETTINGS["home_lat"]), float(db.DEFAULT_SETTINGS["home_lon"])
    cache = {r["place"]: (r["lat"], r["lon"]) for r in con.execute("SELECT * FROM geocache")}

    def dist(row):
        d = geo.distance(row, (hlat, hlon), cache)
        return None if d is None else round(d)

    def point(row):
        """(lat, lon, approximate) for the map: the listing's own pin, else its town."""
        if row.get("lat") is not None and row.get("lon") is not None:
            return row["lat"], row["lon"], False
        c = cache.get(geo.place_key(row.get("location")))
        return (c[0], c[1], True) if c and c[0] is not None else (None, None, None)
    dist.point = point
    dist.home = (hlat, hlon)
    return dist


LIST_COLS = """id, source, category, deck_in, engine, url, title, price, first_price, strike_price, location, image, seller_type,
  listed_at, first_seen, last_seen, status, relevant, year, make, model, family, trim, seats, hours,
  miles, turbo, is_dealer, is_new, motivated, detail_misses, extras, red_flags, summary, expected, comps, deal_pct, score,
  reasons, starred, hidden, notes, expected_base, usage_note, offer_open, offer_aim, offer_walk, offer_rough, equipment, usage_doubt, lat, lon, new_price, new_comps, expected_sold, sold_comps, sold_basis,
  trailer_type, len_ft, width_ft, height_ft, axles, gvwr_lb, brakes, utv_fit,
  units, track_in, cc, stage, stage_ts, alerted_score, img_file, cut_at, last_checked,
  (SELECT 1 FROM corrections c WHERE c.listing_id = listings.id) corrected,
  (SELECT verdict FROM feedback f WHERE f.listing_id = listings.id ORDER BY ts DESC LIMIT 1) feedback"""


@app.get("/api/listings")
def listings(request: Request, include_gone: int = 0, include_irrelevant: int = 0):
    """Every live listing, for the dashboard (14k+ rows once the deep sweep ran: ~35 MB of JSON).
    Built once per change of the data, gzipped (~6 MB), and answered with 304 when the browser's
    copy is current - the 2-minute refresh usually downloads nothing."""
    con = connect()
    where = ["parsed = 1"]
    if not include_irrelevant:
        where.append("relevant = 1")
    if not include_gone:
        where.append("status IN ('active','pending')")
    where_sql = " AND ".join(where)
    # listings_rev is bumped by every writer (scans, rescoring, the edit endpoint); the counts are a backstop
    version = tuple(con.execute(f"SELECT COUNT(*), MAX(last_seen) FROM listings WHERE {where_sql}").fetchone())
    st = db.settings(con)
    max_mi = int(st.get("feed_max_mi") or 0)
    # a Facebook listing no search, sweep or page check has seen in a full sweep cycle is almost always
    # deleted - its page check (which can be weeks away with 35k listings) decides for the records, but
    # the dashboard stops showing it now. Starred ones always show.
    unseen_before = db.now() - scan.stale_after(st)
    key = (where_sql, version, tuple(con.execute("SELECT COUNT(*), TOTAL(lat) FROM geocache").fetchone()),
           st.get("home_lat"), st.get("home_lon"), st.get("listings_rev"), max_mi, db.now() // 3600)
    with _LISTINGS_BUILD:       # two tabs refreshing after a scan build it once, not twice in parallel
        hit = _LISTINGS_CACHE.get(where_sql)
        if not hit or hit["key"] != key:
            dist = _geo(con)
            shown = []
            for r in con.execute(f"SELECT {LIST_COLS} FROM listings WHERE {where_sql}").fetchall():
                d = _card(r, dist)
                if max_mi and d.get("distance") is not None and d["distance"] > max_mi and not d.get("starred"):
                    continue        # too far to drive for; still a comp for pricing nearby ones
                if d.get("source") == "facebook" and (d.get("last_seen") or 0) < unseen_before and not d.get("starred"):
                    continue        # probably deleted (see above)
                shown.append(d)
            # only what the filters, table and map need; a card's details come from /api/cards when shown
            out = [{k: d[k] for k in LIGHT if k in d} for d in one_card_per_machine(shown)]
            body = json.dumps(out, separators=(",", ":")).encode()
            hit = _LISTINGS_CACHE[where_sql] = {"key": key, "gz": gzip.compress(body, 5),
                                                "etag": '"' + hashlib.md5(body).hexdigest() + '"',
                                                "home": f"{dist.home[0]},{dist.home[1]}"}
    headers = {"X-Home": hit["home"], "ETag": hit["etag"], "Cache-Control": "private, no-cache", "Vary": "Accept-Encoding"}
    if request.headers.get("if-none-match") == hit["etag"]:
        return Response(status_code=304, headers=headers)
    if "gzip" in (request.headers.get("accept-encoding") or ""):
        return Response(hit["gz"], media_type="application/json", headers={**headers, "Content-Encoding": "gzip"})
    return Response(gzip.decompress(hit["gz"]), media_type="application/json", headers=headers)


# the slim feed: everything filtering, sorting, merging copies, the table and the map read (38k+ rows)
LIGHT = ("id", "source", "category", "family", "model", "year", "price", "score", "comps", "deal_pct", "expected",
         "distance", "lat", "lon", "approx", "location", "title", "url", "dealer", "status", "hidden", "starred",
         "stage", "notes", "feedback", "listed_at", "first_seen", "detail_misses", "is_new", "utv_fit", "miles",
         "hours", "offer_aim", "alerted_score", "cut_at", "expected_sold", "posted", "make", "with_trailer")


def one_card_per_machine(cards: list[dict]) -> list[dict]:
    """The same machine posted more than once (both sites, a repost, a dealer's duplicate ads) is one card with
    "posted N times" (the feed's `posted`; the page adds the copies it merges itself). Same rule as the alerts
    (scan.first_copy): same title + price, and the other site or the same town; plus the same year and length.
    Kept: the one Jon starred, staged or wrote a note on, else the one confirmed most recently. A copy he has
    touched is never dropped."""
    groups: dict[tuple, list[dict]] = {}
    for d in cards:
        groups.setdefault((db.title_key(d.get("title")), d.get("price"), d.get("year"), d.get("len_ft")), []).append(d)
    out = []
    for key, group in groups.items():
        if len(group) == 1 or not key[0] or not key[1]:
            out.extend(group)
            continue
        touched = lambda d: bool(d.get("starred") or d.get("stage") or d.get("notes"))
        group.sort(key=lambda d: (touched(d), d.get("status") == "active", max(d.get("last_seen") or 0, d.get("last_checked") or 0)), reverse=True)
        kept = []
        for d in group:
            same = [k for k in kept if k.get("source") != d.get("source")
                    or (k.get("location") or "").lower() == (d.get("location") or "").lower()]
            if same and not touched(d):
                same[0]["posted"] = same[0].get("posted", 1) + 1
            else:
                kept.append(d)
        out.extend(kept)
    return out


def _card(r, dist) -> dict:
    """A listing as the page wants it: distance, map point, dealer flag, a photo that still loads; no empties."""
    d = db.row_dict(r)
    d["distance"] = dist(d)
    d["lat"], d["lon"], d["approx"] = dist.point(d)
    d["dealer"] = bool(d["is_dealer"] == 1 or d["seller_type"] == "dealer")
    d["image"] = images.public(d)
    d.pop("img_file", None)
    if d.get("category") != "trailer" and '"trailer"' in (d.get("equipment") or ""):
        d["with_trailer"] = 1    # a machine sold with its trailer: Jon needs both (11/27)
    if d.get("red_flags"):       # 0 noise / 1 note / 2 problem for each flag, so the card can colour them
        d["flag_levels"] = flaglib.of_row(d)
    # empty fields are most of the bytes; the page treats missing like null / empty
    return {k: v for k, v in d.items() if v is not None and v != "" and v != []}


@app.post("/api/cards")
def cards(body: dict = Body(...)):
    """Full details for the listings on screen (the feed only carries what filtering needs)."""
    ids = [str(i) for i in (body.get("ids") or [])][:300]
    if not ids:
        return []
    con = connect()
    dist = _geo(con)
    return [_card(r, dist) for r in con.execute(
        f"SELECT {LIST_COLS} FROM listings WHERE id IN ({','.join('?' * len(ids))})", ids).fetchall()]


IMG_NAME = re.compile(r"^[0-9a-f]{20}\.jpg$")


@app.get("/img/{name}")
def image(name: str):
    """Our copy of a listing photo (images.py). Named by a hash, never changes: cache it for a month."""
    if not IMG_NAME.match(name):
        raise HTTPException(404, "no such image")
    path = os.path.join(images.IMG_DIR, name)
    if not os.path.exists(path):
        raise HTTPException(404, "no such image")
    return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=2592000, immutable"})


_LISTINGS_CACHE: dict = {}
# written by deploy/remote-install.sh; the installer checks the running service reports this release
try:
    RELEASE = (Path(__file__).parent / "RELEASE").read_text().strip()
except OSError:
    RELEASE = "dev"
_LISTINGS_BUILD = threading.Lock()


@app.get("/api/search")
def search(q: str):
    """Listing ids whose ad text matches - the dashboard only holds titles/summaries, not descriptions."""
    q = q.strip()
    if len(q) < 2:
        return []
    con = connect()
    like = f"%{q}%"
    return [r["id"] for r in con.execute(
        """SELECT id FROM listings WHERE status IN ('active', 'pending') AND relevant = 1 AND (
             title LIKE ? OR description LIKE ? OR summary LIKE ? OR extras LIKE ? OR model LIKE ? OR notes LIKE ?)""",
        (like,) * 6)]


@app.get("/api/listing/{lid:path}/history")
def history(lid: str):
    con = connect()
    return [dict(r) for r in con.execute(
        "SELECT ts, price FROM price_history WHERE listing_id = ? ORDER BY ts", (lid,))]


@app.post("/api/listing/{lid:path}")
def mark(lid: str, body: dict = Body(...)):
    con = connect()
    if not con.execute("SELECT 1 FROM listings WHERE id = ?", (lid,)).fetchone():
        raise HTTPException(404, "no such listing")
    for k in ("starred", "hidden"):
        if k in body:
            con.execute(f"UPDATE listings SET {k} = ? WHERE id = ?", (1 if body[k] else 0, lid))
    if "notes" in body:
        note = str(body["notes"] or "").strip()[:2000]
        con.execute("UPDATE listings SET notes = ? WHERE id = ?", (note or None, lid))
    if body.get("gone"):     # "Gone" button: the listing is no longer up (Jon checked); searches won't bring it back
        con.execute("UPDATE listings SET status = 'gone', user_gone = 1, last_checked = ? WHERE id = ?", (db.now(), lid))
        score.mark_ended(con)
    if "stage" in body:     # buying workflow; a stage implies watching, except once it's bought or passed on
        stage = body["stage"] or None
        if stage is not None and stage not in db.STAGES:
            raise HTTPException(400, f"stage must be one of {', '.join(db.STAGES)}")
        # clearing the stage leaves the star as it is (it used to write NULL into a NOT NULL column and fail)
        star = None if stage is None else 0 if stage in ("purchased", "passed") else 1
        con.execute("UPDATE listings SET stage = ?, stage_ts = ?, starred = COALESCE(?, starred, 0) WHERE id = ?",
                    (stage, db.now() if stage else None, star, lid))
        if stage is not None:
            body.setdefault("starred", bool(star))
    if "starred" in body:   # watching starts from the current price/status
        con.execute("""UPDATE listings SET watch_price = CASE WHEN starred = 1 THEN price END,
                         watch_status = CASE WHEN starred = 1 THEN status END WHERE id = ?""", (lid,))
    db.bump_rev(con)        # the cached listings feed must not answer 304 with the old star / note
    con.commit()
    return {"ok": True}


@app.post("/api/correct/{lid:path}")   # own prefix: POST /api/listing/{lid:path} would swallow /correct
def correct(lid: str, body: dict = Body(...)):
    """Jon overrides what the model read. Fields: family, year, miles, hours, is_dealer, red_flags (list),
    equipment (list), relevant. A null clears that field's correction; {} clears them all."""
    con = connect()
    r = con.execute("SELECT category FROM listings WHERE id = ?", (lid,)).fetchone()
    if not r:
        raise HTTPException(404, "no such listing")
    c = db.correction(con, lid)
    for k, v in body.items():
        if k not in db.CORRECTABLE:
            raise HTTPException(400, f"can't correct {k}")
        if v is None:
            c.pop(k, None)
            continue
        if k == "family" and v not in FAMILY_CATEGORY:
            raise HTTPException(400, "unknown model")
        if k in ("year", "miles", "hours"):
            try:
                v = int(v)
            except (TypeError, ValueError):
                raise HTTPException(400, f"{k} must be a whole number")
            if (k == "year" and not 1965 <= v <= 2030) or (k != "year" and not 0 <= v <= 500000):
                raise HTTPException(400, f"{k} out of range")
        if k in ("is_dealer", "relevant"):
            v = 1 if v else 0
        if k == "red_flags":
            if not isinstance(v, list):
                raise HTTPException(400, "red_flags must be a list")
            v = [str(x).strip()[:80] for x in v if str(x).strip()][:6]
        if k == "equipment":
            cat = FAMILY_CATEGORY.get(c.get("family") or "", r["category"]) if "family" in c or "family" in body else r["category"]
            allowed = set(APPLIES.get(cat, ())) | set(TRIM_FEATS)
            if not isinstance(v, list) or any(x not in allowed for x in v):
                raise HTTPException(400, f"equipment must be some of {', '.join(sorted(allowed)) or 'nothing for this category'}")
        c[k] = v
    if not body or not c:
        con.execute("DELETE FROM corrections WHERE listing_id = ?", (lid,))
        con.execute("UPDATE listings SET parsed = 0, equipment = NULL WHERE id = ?", (lid,))   # re-read the ad as the model saw it
    else:
        con.execute("INSERT OR REPLACE INTO corrections(listing_id, data, ts) VALUES (?, ?, ?)", (lid, json.dumps(c), db.now()))
        db.apply_correction(con, lid, c)
        if "equipment" not in c:
            con.execute("UPDATE listings SET equipment = NULL WHERE id = ?", (lid,))   # re-detect from the text
    con.commit()
    score.rescore_all(con)       # the card shows the corrected price right away
    _MARKET_CACHE.clear()
    return {"ok": True, "correction": c}


@app.post("/api/trip")
def start_trip(body: dict = Body(...)):
    """Move the search area somewhere for a while: {"place": "Appleton, WI", "zip": "54911",
    "fb_location": "appleton", "until": "2026-11-08"}. The home area is saved and comes back at the
    first scan after 'until' (end of that day), or right away with DELETE /api/trip."""
    place, zipc = str(body.get("place") or "").strip(), str(body.get("zip") or "").strip()
    slug = re.sub(r"[^a-z0-9-]", "", str(body.get("fb_location") or "").strip().lower())
    if not place or not re.fullmatch(r"\d{5}", zipc) or not slug:
        raise HTTPException(400, "need the place (City, ST), a 5-digit ZIP and Facebook's city name")
    try:
        end = datetime.date.fromisoformat(str(body.get("until") or ""))
    except ValueError:
        raise HTTPException(400, "until must be a date like 2026-11-08")
    until = int(datetime.datetime.combine(end, datetime.time(23, 59)).timestamp())
    if until <= db.now() or until > db.now() + 60 * 86400:
        raise HTTPException(400, "the return date must be in the next 60 days")
    try:
        r = httpx.get("https://nominatim.openstreetmap.org/search", timeout=15, headers={"User-Agent": geo.UA},
                      params={"q": place, "format": "json", "limit": 1, "countrycodes": "us", "featureType": "settlement"})
        hit = r.json()[:1] if r.status_code == 200 else []
    except (httpx.HTTPError, ValueError):
        hit = []
    if not hit:
        raise HTTPException(400, f"couldn't find {place} on the map - try 'City, ST'")
    con = connect()
    st = db.settings(con)
    home = (db.trip(st) or {}).get("home") or {k: st.get(k) for k in db.HOME_KEYS}   # a trip from a trip keeps the real home
    con.execute("INSERT OR REPLACE INTO settings(key, value) VALUES ('trip', ?)",
                (json.dumps({"place": place, "until": until, "home": home}),))
    con.executemany("INSERT OR REPLACE INTO settings(key, value) VALUES (?, ?)",
                    [("home_label", f"{place} (trip)"), ("home_zip", zipc), ("fb_location", slug),
                     ("home_lat", f"{float(hit[0]['lat']):.4f}"), ("home_lon", f"{float(hit[0]['lon']):.4f}")])
    db.bump_rev(con)
    con.commit()
    return {"ok": True, "trip": db.trip(db.settings(con))}


@app.delete("/api/trip")
def end_trip():
    con = connect()
    return {"ok": True, "ended": db.end_trip_if_due(con, force=True)}


@app.get("/api/alerts")
def alert_activity(limit: int = 80):
    """Why recent candidates alerted or didn't, newest first."""
    con = connect()
    return [dict(r) for r in con.execute(
        """SELECT a.ts, a.listing_id, a.outcome, a.reason, l.title, l.url, l.price, l.score, l.category
           FROM alert_activity a LEFT JOIN listings l ON l.id = a.listing_id
           ORDER BY a.ts DESC LIMIT ?""", (max(1, min(limit, 500)),))]


@app.get("/api/market")
def market(family: str):
    """Asking prices by year for one family, plus the expected-price curve."""
    con = connect()
    rows = [dict(r) for r in con.execute(
        """SELECT id, title, year, price, status, is_dealer, seller_type, url, miles, hours, location,
                  deck_in, is_new
           FROM listings WHERE relevant = 1 AND family = ? AND price >= 300
           ORDER BY year""", (family,))]
    pts = [p for p in rows if p["year"]]
    undated = sorted(p["price"] for p in rows if not p["year"])
    comps, _ = _market_inputs(con)
    years = sorted({p["year"] for p in pts})
    curve = []
    if years:
        for y in range(years[0], years[-1] + 1):
            fake = {"id": "", "family": family, "year": y, "category": FAMILY_CATEGORY.get(family),
                    "deck_in": None}
            exp, n, *_ = score.expected_price(fake, comps)
            if exp:
                curve.append({"year": y, "price": exp})
    for p in pts:
        p["dealer"] = bool(p["is_dealer"] == 1 or p["seller_type"] == "dealer")
    return {"points": pts, "curve": curve,
            "undated": {"count": len(undated), "median": undated[len(undated) // 2] if undated else None}}


_MARKET_CACHE: dict = {}


def _market_inputs(con, sold: bool = False):
    """Comps + equipment effects, recomputed only after a scan has finished (they scan the whole table).
    sold=True returns the sold-listing comps instead (what "typically sells around" is based on)."""
    key = tuple(con.execute("SELECT (SELECT MAX(id) FROM runs WHERE finished IS NOT NULL), COUNT(*), MAX(rowid), "
                            "SUM(parsed) FROM listings").fetchone())
    if "comps" not in _MARKET_CACHE or _MARKET_CACHE["key"] != key:
        _MARKET_CACHE.update(key=key, comps=score._comps(con), effects=score.equipment_effects(con), sold=None)
    if sold:
        if _MARKET_CACHE.get("sold") is None:
            _MARKET_CACHE["sold"] = score._comps(con, sold=True)
        return _MARKET_CACHE["sold"], _MARKET_CACHE["effects"]
    return _MARKET_CACHE["comps"], _MARKET_CACHE["effects"]


@app.get("/api/listing/{lid:path}/offer")
def offer_notes(lid: str):
    """The offer-guidance notes, loaded when a card's Offer box is opened (a third of the feed otherwise)."""
    r = connect().execute("SELECT offer_notes FROM listings WHERE id = ?", (lid,)).fetchone()
    if not r:
        raise HTTPException(404, "no such listing")
    return {"notes": json.loads(r["offer_notes"] or "[]")}


@app.get("/api/listing/{lid:path}/why")
def why(lid: str):
    """How this listing's typical price was reached: the comps that went into it, each lined up to this
    machine, plus the sold comps behind "typically sells around"."""
    con = connect()
    r = con.execute("SELECT * FROM listings WHERE id = ?", (lid,)).fetchone()
    if not r:
        raise HTTPException(404, "no such listing")
    listing = dict(r)
    if listing["usage_doubt"]:      # the scorer ignores doubtful use; so does the explanation
        listing["miles"] = listing["hours"] = None
    out = {}
    for kind in ("asking", "sold"):
        comps, effects = _market_inputs(con, sold=kind == "sold")
        trace: dict = {}
        exp, n, base, note, pre = score.expected_price(listing, comps, effects, trace)
        ids = [c["id"] for c in trace.get("comps", [])]
        rows = {x["id"]: dict(x) for x in con.execute(
            f"""SELECT id, title, url, source, year, price, end_price, miles, hours, status, location, equipment,
                       is_dealer, seller_type, listed_at, ended_at FROM listings WHERE id IN ({",".join("?" * len(ids))})""", ids)} if ids else {}
        shown = []
        for c in trace.get("comps", []):
            x = rows.get(c["id"])
            if not x:
                continue
            shown.append({**c, "title": x["title"], "url": x["url"], "source": x["source"], "year": x["year"],
                          "asked": x["price"], "last_price": x["end_price"] or x["price"], "miles": x["miles"], "hours": x["hours"],
                          "status": x["status"], "location": x["location"], "dealer": bool(x["is_dealer"] == 1 or x["seller_type"] == "dealer"),
                          "equipment": json.loads(x["equipment"] or "[]"), "ended_at": x["ended_at"]})
        shown.sort(key=lambda c: (c.get("adjusted") is None, c.get("adjusted") or 0))
        out[kind] = {"expected": exp, "n": n, "base": base, "pre": pre, "note": note, "method": trace.get("method"),
                     "metric": trace.get("metric"), "slope": trace.get("slope"), "typical_use": trace.get("typical_use"),
                     "effects": trace.get("effects"), "units": trace.get("units", 1), "comps": shown}
    out["listing"] = {k: listing[k] for k in ("id", "title", "price", "year", "family", "miles", "hours", "equipment",
                                              "expected", "expected_sold", "sold_basis", "sold_comps", "comps", "usage_doubt",
                                              "new_price", "new_comps", "usage_note")}
    return out


@app.get("/api/trends")
def trends(category: str):
    """Weekly market pulse for a category: supply, pricing vs typical, and how fast things go."""
    con = connect()
    wk = "strftime('%Y-%W', {col}, 'unixepoch', 'localtime')"
    new = {r["w"]: dict(r) for r in con.execute(
        f"""SELECT {wk.format(col='COALESCE(listed_at, first_seen)')} w, COUNT(*) n, MIN(COALESCE(listed_at, first_seen)) t
            FROM listings WHERE relevant = 1 AND category = ? AND COALESCE(is_new, 0) = 0
              AND COALESCE(listed_at, first_seen) > ? GROUP BY w""", (category, db.now() - 120 * 86400))}
    pct: dict[str, list] = {}
    for r in con.execute(
            f"""SELECT {wk.format(col='COALESCE(listed_at, first_seen)')} w, deal_pct FROM listings
                WHERE relevant = 1 AND category = ? AND COALESCE(is_new, 0) = 0 AND deal_pct IS NOT NULL
                  AND COALESCE(listed_at, first_seen) > ?""", (category, db.now() - 120 * 86400)):
        pct.setdefault(r["w"], []).append(r["deal_pct"])
    sold_vs: dict[str, list] = {}
    for r in con.execute(
            f"""SELECT {wk.format(col='ended_at')} w, COALESCE(end_price, price) * 1.0 / expected q FROM listings
                WHERE relevant = 1 AND category = ? AND status = 'sold' AND COALESCE(is_new, 0) = 0
                  AND COALESCE(expected, 0) > 0 AND ended_at > ?""", (category, db.now() - 120 * 86400)):
        if 0.4 <= r["q"] <= 1.6:
            sold_vs.setdefault(r["w"], []).append(r["q"])
    ended: dict[str, list] = {}
    for r in con.execute(
            f"""SELECT {wk.format(col='ended_at')} w, ended_at - COALESCE(listed_at, first_seen) secs FROM listings
                WHERE relevant = 1 AND category = ? AND COALESCE(is_new, 0) = 0 AND ended_at > ?""",
            (category, db.now() - 120 * 86400)):
        ended.setdefault(r["w"], []).append(max(0, r["secs"] or 0) / 86400)
    import statistics as st
    out = []
    for w in sorted(set(new) | set(ended)):
        p = pct.get(w, [])
        e = ended.get(w, [])
        out.append({"week": w, "start": new.get(w, {}).get("t"), "new": new.get(w, {}).get("n", 0),
                    "vs_typical": round(-st.median(p) * 100, 1) if len(p) >= 3 else None,   # + = asking above typical
                    "priced": len(p), "ended": len(e), "days_listed": round(st.median(e), 1) if e else None,
                    "sold_vs_typical": round((st.median(sold_vs[w]) - 1) * 100, 1) if len(sold_vs.get(w, [])) >= 3 else None})
    return out


@app.get("/api/scorecard")
def scorecard():
    """How well the score has predicted what sells, what the pricing has learned, and the daily history."""
    con = connect()
    comps, _ = _market_inputs(con)
    out = score.scorecard(con, comps)
    out["history"] = [dict(json.loads(r["data"]), day=r["day"]) for r in con.execute(
        "SELECT day, data FROM scorecard_log ORDER BY day DESC LIMIT 30")]
    return out


@app.get("/api/ended")
def ended(family: str):
    """Recently sold or removed listings of one family - last asking price is the closest thing to a sold price."""
    con = connect()
    return [dict(r) for r in con.execute(
        """SELECT title, url, source, year, miles, hours, deck_in, len_ft, width_ft, first_price, end_price, status,
                  ended_at, (ended_at - COALESCE(listed_at, first_seen)) / 86400 days
           FROM listings WHERE family = ? AND ended_at IS NOT NULL AND relevant = 1 AND COALESCE(is_new, 0) = 0
           ORDER BY ended_at DESC LIMIT 40""", (family,))]


CONDITION = {"excellent": 1.05, "good": 1.0, "fair": 0.9, "needs work": 0.75}


def _appraisal(body: dict) -> dict:
    con = connect()
    cat = body.get("category")
    if cat not in CATEGORIES:
        raise HTTPException(400, "unknown category")
    def num(k):
        v = str(body.get(k) or "").strip()
        if not v:
            return None
        try:
            f = float(v)
            if not math.isfinite(f):
                raise ValueError
            return f
        except ValueError:
            raise HTTPException(400, f"{k} must be a number")
    me = {"id": "", "category": cat, "family": body.get("family"), "year": int(num("year")) if num("year") else None,
          "miles": int(num("miles")) if num("miles") else None, "hours": int(num("hours")) if num("hours") else None,
          "deck_in": int(num("deck_in")) if num("deck_in") else None, "len_ft": num("len_ft"),
          "axles": int(num("axles")) if num("axles") else None,
          "equipment": json.dumps([f for f in (body.get("equipment") or []) if isinstance(f, str)])}
    # a form that switched category can still carry the other category's fields: they would send a UTV
    # through trailer pricing or a trailer through mileage adjustments
    if cat != "trailer":
        me["len_ft"] = me["axles"] = None
    else:
        me["miles"] = me["hours"] = None
    if cat != "mower":
        me["deck_in"] = None
    comps, effects = _market_inputs(con)
    exp, n, base, note, pre = score.expected_price(me, comps, effects)
    cond = CONDITION.get(body.get("condition") or "good", 1.0)
    pace = score.days_to_sell(con).get(me["family"])
    # closest comparable listings (same family): nearest year, then use, then size
    rows = con.execute("""SELECT title, url, source, year, miles, hours, deck_in, len_ft, price, status, is_dealer,
                                 seller_type, location FROM listings
                          WHERE family = ? AND relevant = 1 AND COALESCE(is_new, 0) = 0 AND price >= 100
                            AND last_seen > ?""", (me["family"], db.now() - 180 * 86400)).fetchall()

    def distance(r):
        d = abs((r["year"] or 0) - (me["year"] or r["year"] or 0)) * 2 if me["year"] else 0
        for k, unit in (("miles", 2000), ("hours", 150)):
            if me[k] is not None and r[k] is not None:
                d += abs(r[k] - me[k]) / unit
        if me["deck_in"] and r["deck_in"]:
            d += abs(r["deck_in"] - me["deck_in"]) / 6
        if me["len_ft"] and r["len_ft"]:
            d += abs(r["len_ft"] - me["len_ft"]) / 2
        return d
    near = sorted(rows, key=distance)[:8]
    result = {"typical": exp, "comps": n, "note": note, "condition": body.get("condition") or "good",
              "days_to_sell": pace, "similar": [dict(r) for r in near]}
    rough = False
    if not exp:
        # too few for a proper typical: rough price from the closest few listings, labeled as such
        priced = [r["price"] for r in near[:5] if r["price"]]
        if len(priced) >= 2:
            import statistics as st
            exp, rough = int(st.median(priced)), True
    result["rough"] = rough
    if exp:
        result["typical"] = exp
        target = exp * cond
        result.update(list_price=score._nice(target * 1.06 + 99), target=score._nice(target),
                      quick_sale=score._nice(target * 0.9))
    return result


@app.post("/api/appraise")
def appraise(body: dict = Body(...)):
    return _appraisal(body)


_DRAFT_LOCK = asyncio.Semaphore(1)


@app.post("/api/appraise/draft")
async def appraise_draft(body: dict = Body(...)):
    """Local model writes a for-sale ad from the seller's details (only when asked - it takes a few seconds)."""
    a = _appraisal(body)
    facts = {k: v for k, v in body.items() if v not in (None, "", [])}
    price = a.get("list_price")
    prompt = (
        "Write a Facebook Marketplace / Craigslist for-sale ad for a private seller in Minnesota. Plain, honest, "
        "friendly; no emojis, no hype words like 'beast' or 'must see'. Structure: a title line (year make model "
        "and the key selling point), then 3-6 short lines of details (use, maintenance, equipment, condition "
        "including any flaws they mentioned), then pickup/payment terms (cash, local pickup, serious buyers). "
        "Only use facts given; do not invent service history, features, or a model year - if no year is given, "
        "do not mention one.\n\n"
        f"Details: {json.dumps(facts)}\n"
        + (f"Asking price: ${price:,}\n" if price else "") +
        "Return just the ad text.")
    async with _DRAFT_LOCK, httpx.AsyncClient() as http:
        r = await http.post(f"{OLLAMA_URL}/api/generate", json={
            "model": OLLAMA_MODEL, "prompt": prompt, "stream": False, "think": False,
            "keep_alive": "30m", "options": {"temperature": 0.2}}, timeout=110)
    r.raise_for_status()
    text = r.json().get("response", "").strip()
    if not facts.get("year"):   # belt and braces: never let the model invent a model year
        text = re.sub(r"\b(19[6-9]\d|20[0-3]\d)\s+(?=[A-Z])", "", text)
    return {"text": text, "list_price": price}


@app.get("/api/families")
def families():
    con = connect()
    counts = {r["family"]: r["n"] for r in con.execute(
        "SELECT family, COUNT(*) n FROM listings WHERE relevant = 1 AND family IS NOT NULL GROUP BY family")}
    return [{"family": f, "category": c, "count": counts[f]}
            for c, cf in CATEGORIES.items() for f in cf["families"] if counts.get(f)]


@app.get("/api/categories")
def categories():
    return [{"key": k, "label": c["label"], "emoji": c["emoji"], "families": c["families"],
             "equipment": list(APPLIES.get(k, ()))} for k, c in CATEGORIES.items()]


@app.get("/api/settings")
def get_settings():
    con = connect()
    st = db.settings(con)
    st["fb_proxy"] = _mask_proxy(st.get("fb_proxy") or "")
    return {"settings": st, "alert_rules": db.alert_rules(st), "scan_every": db.scan_every(st), "trip": db.trip(st),
            "searches": [dict(r) for r in con.execute("SELECT * FROM searches ORDER BY category, id")]}


# key -> (min, max, blank allowed)
NUMERIC = {"radius_mi": (5, 500, False), "alert_threshold": (0, 100, False), "feed_max_mi": (0, 2000, False), "tow_capacity_lb": (0, 40000, True),
           "alert_min_pct": (0, 90, False), "alert_min_usd": (0, 100000, False), "alert_max_age_days": (0, 365, False),
           "fresh_window_min": (5, 1440, False), "fresh_min_score": (0, 100, False),
           "home_lat": (-90, 90, False), "home_lon": (-180, 180, False)}
EDITABLE = {"scan_every", "alert_max_age_days", "alert_min_pct", "alert_min_usd", "fb_proxy", "fb_route", "tow_capacity_lb", "radius_mi", "alert_threshold", "alert_private_only", "alert_rules", "fresh_window_min", "fresh_min_score",
            "active_hours", "home_zip", "home_lat", "home_lon", "home_label", "fb_location", "feed_max_mi"}


@app.put("/api/settings")
def put_settings(body: dict = Body(...)):
    con = connect()
    for k, v in body.items():
        if k not in EDITABLE:
            raise HTTPException(400, f"unknown setting {k}")
        if k in NUMERIC:
            lo, hi, blank_ok = NUMERIC[k]
            sv = str(v).strip()
            if not sv and blank_ok:
                v = ""
            else:
                try:
                    f = float(sv)
                except ValueError:
                    raise HTTPException(400, f"{k} must be a number")
                if not lo <= f <= hi:
                    raise HTTPException(400, f"{k} must be between {lo} and {hi}")
                v = str(int(f)) if k not in ("home_lat", "home_lon") else sv
        if k == "fb_route" and v not in ("home", "proxy", "auto"):
            raise HTTPException(400, "fb_route must be home, proxy or auto")
        if k == "fb_proxy":
            v = str(v or "").strip()
            if MASK in v:          # the masked value came back unchanged: keep what we have
                continue
            if v:
                try:
                    proxy_config(v)
                except ValueError as e:
                    raise HTTPException(400, str(e))
        if k == "active_hours":
            m = re.fullmatch(r"(\d{1,2})-(\d{1,2})", str(v).strip())
            if not m or not 0 <= int(m[1]) < int(m[2]) <= 24:
                raise HTTPException(400, "active_hours looks like 6-23 (start before end, within 0-24)")
        if k == "home_zip":
            if not re.fullmatch(r"\d{5}", str(v).strip()):
                raise HTTPException(400, "home_zip must be 5 digits")
            v = str(v).strip()
        if k == "scan_every":
            if not isinstance(v, dict) or any(c not in CATEGORIES for c in v):
                raise HTTPException(400, "scan_every must map categories to minutes")
            try:
                v = {c: int(m) for c, m in v.items()}
            except (TypeError, ValueError):
                raise HTTPException(400, "scan_every minutes must be whole numbers")
            if any(m not in db.SCAN_CHOICES for m in v.values()):
                raise HTTPException(400, f"scan_every minutes must be one of {db.SCAN_CHOICES}")
            v = json.dumps(v)
        if k == "alert_rules":
            if not isinstance(v, dict) or not all(isinstance(r, dict) for r in v.values()):
                raise HTTPException(400, "alert_rules must be an object of objects")
            def whole(r, f):
                """'' or a whole number as text - what the scanner's int() expects ('12000.0' -> '12000')."""
                raw = str(r.get(f) or "").strip()
                if not raw:
                    return ""
                try:
                    return str(int(float(raw)))
                except (ValueError, OverflowError):      # "abc", "nan", "inf"
                    raise HTTPException(400, f"{f} must be a number")
            def models(c, r):
                m = r.get("models") or []
                if not isinstance(m, list) or any(f not in CATEGORIES[c]["families"] for f in m):
                    raise HTTPException(400, f"unknown model for {c}")
                return m
            v = json.dumps({c: {"enabled": bool(r.get("enabled")), "fresh": bool(r.get("fresh")),
                                "digest": bool(r.get("digest", True)), "models": models(c, r),
                                **{f: whole(r, f) for f in ("max_price", "min_year", "max_miles", "max_hours", "within_mi", "min_score", "min_usd")}}
                            for c, r in v.items() if c in CATEGORIES})
        con.execute("INSERT OR REPLACE INTO settings(key, value) VALUES (?, ?)", (k, str(v).strip()))
    con.commit()
    return get_settings()


@app.post("/api/searches")
def add_search(body: dict = Body(...)):
    q = (body.get("query") or "").strip().lower()
    if not q:
        raise HTTPException(400, "query required")
    con = connect()
    cat = body.get("category") if body.get("category") in CATEGORIES else "utv4"
    have = con.execute("SELECT category FROM searches WHERE query = ?", (q,)).fetchone()
    if have:
        raise HTTPException(409, f'"{q}" is already a search under {CATEGORIES[have[0]]["label"]}')
    con.execute("INSERT INTO searches(query, category) VALUES (?, ?)", (q, cat))
    con.commit()
    return get_settings()


@app.patch("/api/searches/{sid}")
def toggle_search(sid: int, body: dict = Body(...)):
    con = connect()
    for k in ("enabled", "quick"):
        if k in body:
            con.execute(f"UPDATE searches SET {k} = ? WHERE id = ?", (1 if body[k] else 0, sid))
    con.commit()
    return get_settings()


@app.delete("/api/searches/{sid}")
def del_search(sid: int):
    con = connect()
    con.execute("DELETE FROM searches WHERE id = ?", (sid,))
    con.commit()
    return get_settings()


@app.get("/api/status")
def status():
    con = connect()
    runs = [dict(r) for r in con.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 8")]
    for r in runs:
        r["errors"] = json.loads(r["errors"]) if r["errors"] else []
    c = con.execute("""SELECT COUNT(*) total,
                         SUM(relevant = 1 AND status IN ('active','pending')) live,
                         SUM(parsed = 0) unparsed FROM listings""").fetchone()
    running = _scanning()
    st = db.settings(con)
    now = db.now()
    route, until = scan.fb_pick_route(st, now)
    fb = {"route": route, "paused_until": until or None, "proxy_configured": bool((st.get("fb_proxy") or "").strip()),
          "mode": st.get("fb_route") or "auto",
          "pauses": {r: int(st.get(f"fb_backoff_until:{r}") or 0) for r in ("home", "proxy")
                     if int(st.get(f"fb_backoff_until:{r}") or 0) > now}}
    return {"runs": runs, "counts": dict(c), "scanning": running, "facebook": fb, "sweep": sweep.status(con),
            "release": RELEASE, "trip": db.trip(st)}


MASK = "********"


def _mask_proxy(url: str) -> str:
    """Never send the proxy password to the browser; a saved value comes back as http://user:********@host:port."""
    m = re.match(r"^(\w+://[^:@/]+:)([^@]*)(@.*)$", url)
    return f"{m.group(1)}{MASK}{m.group(3)}" if m and m.group(2) else url


@app.post("/api/fbtest")
def fbtest(body: dict = Body(...)):
    """Try Facebook through one route right now (a real search + one listing page; ~30-60 s)."""
    route = body.get("route")
    if route not in ("home", "proxy"):
        raise HTTPException(400, "route must be home or proxy")
    try:
        r = subprocess.run([sys.executable, "-m", "app.fbcheck", "--route", route], capture_output=True, text=True,
                           timeout=150, cwd=str(Path(__file__).resolve().parent.parent))
        out = json.loads(r.stdout.strip().splitlines()[-1])
        if out.get("ok"):      # Facebook is answering on this route again: no reason to keep waiting
            con = connect()
            con.execute("DELETE FROM settings WHERE key = ?", (f"fb_backoff_until:{route}",))
            con.commit()
            out["pause_lifted"] = True
        return out
    except subprocess.TimeoutExpired:
        return {"route": route, "ok": False, "error": "timed out after 150 s"}
    except (ValueError, IndexError):
        return {"route": route, "ok": False, "error": (r.stderr or "no output")[-300:]}


_SCAN_STATE = {"t": 0.0, "v": False}


def _scanning() -> bool:
    if time.time() - _SCAN_STATE["t"] > 5:      # several tabs poll this; one systemctl call per 5 s is plenty
        states = subprocess.run(["systemctl", "is-active", "deals-scan.service", "deals-scan-now.service"],
                                capture_output=True, text=True).stdout.split()
        _SCAN_STATE.update(t=time.time(), v="activating" in states)
    return _SCAN_STATE["v"]


@app.post("/api/scan")
def scan_now():
    subprocess.run(["systemctl", "start", "--no-block", "deals-scan-now.service"], check=False)
    return {"ok": True}
