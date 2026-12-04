"""Regression tests for the alert, detail and Craigslist fixes. Plain asserts, no pytest needed:

    DEALS_DB=/tmp/deals-test.db python -m tests.test_scan
"""
import asyncio
import json
import math
import os
import tempfile
import time

os.environ["DEALS_DB"] = os.path.join(tempfile.mkdtemp(), "t.db")
os.environ.setdefault("TELEGRAM_BOT_TOKEN", "x")
os.environ.setdefault("TELEGRAM_CHAT_ID", "1")

from app import db, notify, scan  # noqa: E402
from app.sources import craigslist  # noqa: E402

SENT: list[str] = []
FAIL = {"on": False}


async def fake_send_listing(http, r, header=None, ask=True):
    await asyncio.sleep(0.05)          # widen the window for the overlap test
    if FAIL["on"]:
        return False
    SENT.append(r["id"])
    return True


async def fake_send_text(http, text):
    return not FAIL["on"]

notify.send_listing = fake_send_listing
notify.send_text = fake_send_text


def _says_4_seats(row):
    """Fixture 4-seat machines say so, as real ads do: a "4-seat" listing whose ad never says it has 4 seats is
    priced, and used as a comp, as the 2-seat model (11/21). A test that wants a silent ad gives a description."""
    if row.get("category") == "utv4" and "description" not in row:
        row["description"] = "4 seater"


def reset(rows, **settings):
    db.init()
    con = db.connect()
    con.executescript("DELETE FROM listings; DELETE FROM settings; DELETE FROM alert_log; DELETE FROM scorecard_log; "
                      "DELETE FROM alert_activity; DELETE FROM corrections; DELETE FROM fb_loads; DELETE FROM ring_runs;")   # every test starts clean
    con.commit()
    db.init()
    con.execute("DELETE FROM listings")
    for k, v in settings.items():
        con.execute("INSERT OR REPLACE INTO settings(key, value) VALUES (?, ?)", (k, v))
    t = db.now()
    for i, r in enumerate(rows):
        base = dict(id=f"facebook:{i}", source="facebook", ext_id=str(i), url="u", title=f"t{i}", price=10000,
                    location=None, first_seen=t, last_seen=t, listed_at=t - 60, status="active", parsed=1,
                    relevant=1, category="utv4", family="RZR XP 4", year=2022, score=80, red_flags="[]",
                    is_dealer=0, is_new=0, reasons="[]")
        base.update(r)
        _says_4_seats(base)
        cols = ",".join(base)
        con.execute(f"INSERT INTO listings({cols}) VALUES ({','.join('?' * len(base))})", list(base.values()))
    con.commit()
    SENT.clear()
    FAIL["on"] = False
    return con


def client():
    """API test client that looks like a LAN browser (the gate default-denies unknown sources)."""
    from fastapi.testclient import TestClient
    from app import web
    return TestClient(web.app, headers={"x-real-ip": "10.10.10.50"})


def rules(**per_cat):
    r = db.alert_rules({})
    for cat, v in per_cat.items():
        r[cat].update(v)
    return json.dumps(r)


async def alerts(con):
    return await scan.send_alerts(con, None, db.settings(con))


def test_failed_send_is_retried():
    con = reset([{}])
    FAIL["on"] = True
    asyncio.run(alerts(con))
    row = con.execute("SELECT alerted_score, fresh_alerted FROM listings").fetchone()
    assert row["alerted_score"] is None and row["fresh_alerted"] is None, dict(row)
    FAIL["on"] = False
    asyncio.run(alerts(con))
    assert SENT == ["facebook:0"], SENT
    assert con.execute("SELECT alerted_score FROM listings").fetchone()[0] == 80


def test_fresh_alerts_independent_of_deal_switch():
    con = reset([{"score": 55}], alert_rules=rules(utv4={"enabled": False, "fresh": True}))
    asyncio.run(alerts(con))
    assert SENT == ["facebook:0"], SENT


def test_fresh_skips_red_flags():
    con = reset([{"score": 70, "red_flags": json.dumps(["needs engine work"])}])
    asyncio.run(alerts(con))
    assert SENT == [], SENT


def test_overlapping_scans_alert_once():
    reset([{}, {"id": "facebook:9", "ext_id": "9", "score": 55}])

    async def both():
        await asyncio.gather(scan.send_alerts(db.connect(), None, db.settings(db.connect())),
                             scan.send_alerts(db.connect(), None, db.settings(db.connect())))
    asyncio.run(both())
    assert sorted(SENT) == ["facebook:0", "facebook:9"], SENT


def test_unreadable_detail_is_not_removal():
    con = reset([{"detail_fetched": 1}])      # a listing we had read before, now failing to load
    scan.apply_detail(con, "facebook:0", None, 10000)
    scan.record_miss(con, "facebook:0")
    row = con.execute("SELECT status, detail_fetched, detail_misses FROM listings").fetchone()
    assert (row["status"], row["detail_fetched"], row["detail_misses"]) == ("active", 1, 1), dict(row)
    for _ in range(scan.MAX_DETAIL_MISSES - 1):
        scan.record_miss(con, "facebook:0")
    row = con.execute("SELECT status, detail_fetched FROM listings").fetchone()
    assert (row["status"], row["detail_fetched"]) == ("gone", 1), dict(row)
    scan.apply_detail(con, "facebook:0", {"status": "gone"}, 10000)   # explicit removal still works
    con.commit()


def test_craigslist_result_fields():
    page = '''<ol><li class="cl-static-search-result" title="2021 RZR XP 4">
        <a href="https://www.craigslist.org/view/d/x/abc123">
            <div class="title">2021 RZR XP 4</div>
            <div class="details"><div class="price">$12,000</div>
                <div class="location">
                    Plymouth
                </div></div></a></li>
      <li class="cl-static-search-result" title="No price">
        <a href="https://www.craigslist.org/view/d/y/def456"><div class="title">No price</div>
            <div class="details"><div class="location">Anoka</div></div></a></li></ol>'''
    got = []
    for m in craigslist.ITEM.finditer(page):
        b = m.group("body")
        p, loc = craigslist.PRICE.search(b), craigslist.LOC.search(b)
        got.append((craigslist._price(p.group(1)) if p else None, loc.group(1).strip() if loc else None))
    assert got == [(12000, "Plymouth"), (None, "Anoka")], got


def test_placeholder_price_never_alerts():
    from app import score
    row = {"price": 3, "is_new": 0, "strike_price": None, "first_price": 3, "motivated": 0, "year": 2021,
           "miles": None, "hours": None, "is_dealer": 0, "seller_type": None, "red_flags": "[]", "category": "utv4"}
    s, pct, reasons = score.score(row, 16740, 10)
    assert s < 50 and pct is None and "placeholder" in reasons[0], (s, reasons)


def test_cross_posts_alert_once():
    reset([{"title": "2014 Arctic cat 500 Hdx", "price": 4000},
           {"id": "craigslist:2", "source": "craigslist", "ext_id": "2", "title": "2014 Arctic Cat 500 HDX!", "price": 4000},
           {"id": "craigslist:3", "source": "craigslist", "ext_id": "3", "title": "2014 Arctic cat 500 Hdx", "price": 3500}])
    asyncio.run(alerts(db.connect()))
    assert len(SENT) == 2, SENT          # the $4,000 twin is skipped; the $3,500 repost is a real price change


def test_just_listed_then_deal_alert():
    con = reset([{"score": 55}])
    asyncio.run(alerts(con))
    assert SENT == ["facebook:0"], SENT                      # just-listed alert
    con.execute("UPDATE listings SET score = 85"); con.commit()
    asyncio.run(alerts(con))
    assert SENT == ["facebook:0", "facebook:0"], SENT        # later becomes a great deal -> deal alert


def test_price_drop_realerts():
    con = reset([{"score": 75, "price": 10000}])
    asyncio.run(alerts(con))
    con.execute("UPDATE listings SET price = 7000, score = 90"); con.commit()
    asyncio.run(alerts(con))
    assert SENT == ["facebook:0", "facebook:0"], SENT


def test_twin_blocked_even_after_its_own_alert_price_changes():
    # twin A alerted at $4,000; B is a cross-post at $4,000 -> skipped, even when A later drops to $3,500
    # (A's 12.5% cut re-alerts A itself; B at the old price stays a twin of the original alert)
    con = reset([{"title": "Arctic Cat HDX", "price": 4000},
                 {"id": "craigslist:2", "source": "craigslist", "ext_id": "2", "title": "Arctic Cat HDX", "price": 4000}])
    asyncio.run(alerts(con))
    assert SENT == ["facebook:0"], SENT
    con.execute("UPDATE listings SET price = 3500 WHERE id = 'facebook:0'"); con.commit()
    asyncio.run(alerts(con))
    assert SENT == ["facebook:0", "facebook:0"], SENT


def test_twin_stays_blocked_after_original_realerts_at_new_price():
    # Codex's sequence: A alerts at $4,000 (twin B suppressed) -> A cuts to $3,500 and re-alerts
    # -> B, still at $4,000, must stay suppressed on the next scan
    con = reset([{"title": "Arctic Cat HDX", "price": 4000, "score": 80},
                 {"id": "craigslist:2", "source": "craigslist", "ext_id": "2", "title": "Arctic Cat HDX",
                  "price": 4000, "score": 80}])
    asyncio.run(alerts(con))
    assert SENT == ["facebook:0"], SENT
    con.execute("UPDATE listings SET price = 3500, score = 90 WHERE id = 'facebook:0'"); con.commit()
    asyncio.run(alerts(con))
    assert SENT == ["facebook:0", "facebook:0"], SENT      # price-cut re-alert goes out
    asyncio.run(alerts(con))
    assert SENT == ["facebook:0", "facebook:0"], SENT      # stale $4,000 twin still suppressed


def _family(con, n=12):
    """n used RZR XP 4 comps, 2021-2023, whose price falls with miles."""
    t = db.now()
    for i in range(n):
        year, miles = 2021 + i % 3, 1000 + 1000 * i
        price = int(16000 * 1.08 ** (year - 2022) * (1 - 0.025 * miles / 1000))
        con.execute("""INSERT INTO listings(id, source, ext_id, url, title, price, first_seen, last_seen, status,
                         parsed, relevant, category, family, year, miles, is_new, red_flags, reasons, description)
                       VALUES (?, 'facebook', ?, 'u', 'c', ?, ?, ?, 'active', 1, 1, 'utv4', 'RZR XP 4', ?, ?, 0, '[]', '[]', '4 seater')""",
                    (f"facebook:c{i}", f"c{i}", price, t, t, year, miles))
    con.commit()


def test_usage_moves_typical_the_right_way():
    from app import score
    con = reset([])
    _family(con)
    comps = score._comps(con)
    base_row = {"id": "x", "family": "RZR XP 4", "year": 2022, "category": "utv4", "deck_in": None}
    high = score.expected_price(dict(base_row, miles=15000, hours=None), comps)
    low = score.expected_price(dict(base_row, miles=500, hours=None), comps)
    none = score.expected_price(dict(base_row, miles=None, hours=None), comps)
    assert high[0] < high[2] and "more use" in high[3], high
    assert low[0] > low[2] and "less use" in low[3], low
    assert none[0] == none[2] and none[3] is None, none
    slope = score.usage_slope(comps["RZR XP 4"], "miles", "utv4")
    assert -0.00004 < slope < -0.00001, slope      # learned ~-2.5%/1000 mi, not something wild


def test_offer_numbers_are_ordered():
    from app import score
    con = reset([{"price": 15000, "motivated": 1}])
    r = con.execute("SELECT * FROM listings").fetchone()
    o = score.offer(r, 16000, (16000 - 15000) / 16000, 10)
    assert o["open"] <= o["aim"] <= o["walk"] <= 15000, o
    assert o["open"] >= 15000 * 0.75, o
    great = score.offer(r, 20000, 0.25, 10)            # 25% under typical: don't lowball
    assert great["open"] >= 15000 * 0.95 - 250 and "don't lowball" in " ".join(great["notes"]), great


def test_alert_text_includes_offer():
    con = reset([{"offer_open": 13000, "offer_aim": 13500, "offer_walk": 14500, "usage_note": "−$900 for use"}])
    cap = notify.listing_caption(con.execute("SELECT * FROM listings").fetchone())
    assert "Offer $13,000 · aim $13,500 · walk away above $14,500" in cap and "for use" in cap, cap


def test_trailer_utv_fit():
    from app.score import utv_fit
    t = lambda **k: dict({"category": "trailer", "len_ft": None, "width_ft": None, "height_ft": None,
                          "axles": None, "gvwr_lb": None, "trailer_type": "open"}, **k)
    assert utv_fit(t(len_ft=16, width_ft=7, axles=2)) == "yes"
    assert utv_fit(t(len_ft=16, width_ft=7, axles=2, trailer_type="enclosed", height_ft=7)) == "yes"
    assert utv_fit(t(len_ft=16, width_ft=7, axles=2, trailer_type="enclosed")) == "maybe"      # height unknown
    assert utv_fit(t(len_ft=12, width_ft=6.5, axles=1)) == "maybe"                               # short, single axle
    assert utv_fit(t(len_ft=10, width_ft=5)) == "no"
    assert utv_fit(t(len_ft=16, width_ft=7, axles=2, trailer_type="dump")) == "no"
    assert utv_fit(t()) == "unknown"
    assert utv_fit({"category": "utv4"}) is None
    # 11/21: the top "fits a UTV" card was a 53 ft semi van; a 26,000 lb air-brake trailer and a hay wagon followed
    assert utv_fit(t(len_ft=53, width_ft=8.5, axles=2, trailer_type="enclosed", height_ft=8.5, title="2017 Utility vs2dk #6330")) == "big"
    assert utv_fit(t(len_ft=21.5, width_ft=8.5, gvwr_lb=26000, title="Redi-Haul 26k Equipment Trailer")) == "big"
    assert utv_fit(t(len_ft=19, width_ft=8, title="HD flatbed", description="HD flat bed on 10 ton westendorf gear. Extendable hitch")) == "big"
    assert utv_fit(t(len_ft=20, width_ft=8, axles=2, title="Flatbed", description="Air brakes, pintle hitch")) == "big"
    assert utv_fit(t(title="48' dry van storage trailer")) == "big"
    assert utv_fit(t(len_ft=18, width_ft=7, axles=2, title="Hay wagon with running gear")) == "big"
    # ... while ordinary big-ish pickup trailers still fit
    assert utv_fit(t(len_ft=24, width_ft=8.5, axles=2, gvwr_lb=14000, title="24 ft enclosed car hauler", trailer_type="enclosed", height_ft=7)) == "yes"
    assert utv_fit(t(len_ft=20, width_ft=7, axles=2, gvwr_lb=10000, title="Covered Wagon 20 ft car hauler, semi-gloss black")) == "yes"
    assert utv_fit(t(len_ft=16, width_ft=7, axles=2, title="16 ft utility", description="Hauled my 53 hp tractor. Brakes on both axles.")) == "yes"
    # the first wording list also caught these (preview on live data, 11/21): hundreds of ordinary trailers
    assert utv_fit(t(len_ft=24, width_ft=8.5, axles=2, title="2026 Rock Solid Cargo 8.5 X 24 TA", trailer_type="enclosed", height_ft=7,
                     description=".080 exterior siding, providing a smooth finish with semi-screwless seams")) == "yes"
    assert utv_fit(t(len_ft=20, width_ft=6.9, axles=2, gvwr_lb=14000, title="2026 BIG TEX 14EB-20 83x20 14k equipment trailer",
                     description="RUNNING GEAR: 14,000# GVWR Tandem 7,000# Spring Cambered Axles Electric brakes")) == "yes"
    assert utv_fit(t(len_ft=22, width_ft=8, axles=2, gvwr_lb=9995, title="2024 Triton lowboy hd 22' x 8' electric brakes enclosed trailer",
                     trailer_type="enclosed", height_ft=7)) == "yes"


def test_trailer_alerts_gate_on_fit():
    base = {"category": "trailer", "family": "Open utility (rails / mesh sides)"}
    con = reset([dict(base, utv_fit="yes", score=80),
                 dict(base, id="facebook:1", ext_id="1", title="small", utv_fit="no", score=80),
                 dict(base, id="facebook:2", ext_id="2", title="steal", utv_fit="no", score=90),
                 dict(base, id="facebook:3", ext_id="3", title="fresh small", utv_fit="maybe", score=55)])
    asyncio.run(alerts(con))
    # only the one that fits a 4-seat UTV: the trailer is for hauling the UTV (11/14 - a small one used to alert at 85+)
    assert sorted(SENT) == ["facebook:0"], SENT
    why = {r["listing_id"]: r["reason"] for r in con.execute("SELECT listing_id, reason FROM alert_activity WHERE outcome = 'skipped'")}
    assert "fit a 4-seat UTV" in why["facebook:2"], why


def test_rough_offer_without_comps():
    from app import score
    con = reset([{"price": 13400}])
    r = con.execute("SELECT * FROM listings").fetchone()
    o = score.offer(r, None, None, 2)
    assert o and o["rough"] and o["walk"] == 13400 and o["open"] <= o["aim"] < 13400, o
    assert "standard private-sale numbers" in o["notes"][0], o["notes"][0]
    assert score.offer(dict(r) | {"price": 3}, None, None, 2) is None       # placeholder price


def test_equipment_detection():
    from app.equipment import detect
    d = lambda title, desc="", cat="utv4": detect({"category": cat, "title": title, "description": desc,
                                                   "extras": "[]", "summary": ""})
    assert d("2022 Ranger XP 1000 NorthStar Ultimate") == ["cab", "heat", "ac"]
    assert d("Defender MAX", "full cab with heat and AC, plow") == ["cab", "heat", "ac", "plow"]
    assert d("RZR XP 4", "comes with 7x14 tandem trailer") == ["trailer"]
    assert d("RZR XP 4", "trailer not included") == []
    assert d("AC Wildcat 4X") == [] and d("General 4", "heated grips") == []
    assert d("Sportsman 570", "with plow", cat="atv") == ["plow"] and d("Toro", cat="mower") == []


def test_equipment_moves_typical():
    import json as _j
    from app import score
    con = reset([])
    _family(con)
    con.execute("UPDATE listings SET equipment = ? WHERE id IN ('facebook:c0','facebook:c1','facebook:c2')",
                (_j.dumps(["cab", "heat"]),))
    con.execute("UPDATE listings SET equipment = '[]' WHERE equipment IS NULL"); con.commit()
    comps = score._comps(con)
    eff = {"utv4": {"cab": 0.08, "heat": 0.05, "ac": 0.03, "plow": 600, "trailer": 1500}}
    row = {"id": "x", "family": "RZR XP 4", "year": 2022, "category": "utv4", "deck_in": None, "miles": None, "hours": None}
    cab = score.expected_price(dict(row, equipment='["cab","heat"]'), comps, eff)
    bare = score.expected_price(dict(row, equipment="[]"), comps, eff)
    assert cab[0] > cab[4] and "has cab" in cab[3], cab
    assert bare[0] <= bare[4], bare
    plow = score.expected_price(dict(row, equipment='["plow"]'), comps, eff)
    assert 500 <= plow[0] - bare[0] <= 700, (plow, bare)   # fixed-dollar feature: ~$600 over the same machine without


def test_trailer_priced_per_foot_when_sizes_are_thin():
    from app import score
    con = reset([])
    t = db.now()
    for i, length in enumerate((10, 12, 14, 20, 24)):           # none within 2 ft of 17
        con.execute("""INSERT INTO listings(id, source, ext_id, url, title, price, first_seen, last_seen, status, parsed,
                         relevant, category, family, len_ft, axles, is_new, red_flags, reasons)
                       VALUES (?, 'facebook', ?, 'u', 't', ?, ?, ?, 'active', 1, 1, 'trailer', 'Enclosed cargo', ?, 2, 0, '[]', '[]')""",
                    (f"facebook:t{i}", f"t{i}", length * 400, t, t, length))
    con.commit()
    exp = score.expected_price({"id": "x", "family": "Enclosed cargo", "category": "trailer", "len_ft": 17, "axles": 2,
                                "year": None, "deck_in": None}, score._comps(con))
    assert exp[0] == 17 * 400 and "per foot" in exp[3], exp


def test_watch_alerts_price_drop_pending_and_retry():
    con = reset([{"starred": 1, "watch_price": 15000, "watch_status": "active", "price": 14000, "score": 40}])
    FAIL["on"] = True
    asyncio.run(alerts(con))
    assert SENT == [] and con.execute("SELECT watch_price FROM listings").fetchone()[0] == 15000   # retried later
    FAIL["on"] = False
    asyncio.run(alerts(con))
    assert SENT == ["facebook:0"] and con.execute("SELECT watch_price FROM listings").fetchone()[0] == 14000
    asyncio.run(alerts(con))
    assert SENT == ["facebook:0"], SENT                      # nothing new
    con.execute("UPDATE listings SET status = 'pending'"); con.commit()
    asyncio.run(alerts(con))
    assert SENT == ["facebook:0", "facebook:0"], SENT


def test_ended_tracking_and_days_to_sell():
    from app import score
    t = db.now()
    con = reset([{"id": f"facebook:e{i}", "ext_id": f"e{i}", "title": f"e{i}", "status": "gone",
                  "listed_at": t - (8 + i) * 86400, "price": 12000 + i} for i in range(5)] +
                [{"id": "facebook:live", "ext_id": "live", "status": "active"}])
    score.mark_ended(con)
    rows = con.execute("SELECT ended_at, end_price FROM listings WHERE status = 'gone'").fetchall()
    assert all(r["ended_at"] and r["end_price"] for r in rows), [dict(r) for r in rows]
    assert 9.5 < score.days_to_sell(con)["RZR XP 4"] < 10.5
    con.execute("UPDATE listings SET status = 'active' WHERE id = 'facebook:e0'"); con.commit()
    score.mark_ended(con)                                   # came back -> not ended any more
    assert con.execute("SELECT ended_at FROM listings WHERE id = 'facebook:e0'").fetchone()[0] is None


def test_appraise_endpoint():
    from fastapi.testclient import TestClient
    from app import web
    con = reset([])
    _family(con)
    body = {"category": "utv4", "family": "RZR XP 4", "year": "2022", "miles": "3000", "condition": "good"}
    a = client().post("/api/appraise", json=body).json()
    assert a["typical"] and a["quick_sale"] < a["target"] < a["list_price"], a
    assert len(a["similar"]) == 8 and a["similar"][0]["year"] == 2022, a["similar"][0]
    worse = client().post("/api/appraise", json=dict(body, condition="needs work")).json()
    assert worse["target"] < a["target"], (worse["target"], a["target"])


def test_appraise_rough_when_few_listings():
    from fastapi.testclient import TestClient
    from app import web
    con = reset([{"id": f"facebook:m{i}", "ext_id": f"m{i}", "category": "mower", "year": None,
                  "family": "Cub Cadet RZT S (steering wheel)", "price": p} for i, p in enumerate((1800, 1800, 1500, 2750))])
    a = client().post("/api/appraise", json={"category": "mower", "family": "Cub Cadet RZT S (steering wheel)",
                                                        "hours": "274", "deck_in": "42", "condition": "good"}).json()
    assert a["rough"] and a["typical"] == 1800 and a["list_price"] > a["target"] > a["quick_sale"], a


def test_sold_search_url():
    from app.sources.facebook import search_url
    assert "availability=out%20of%20stock" in search_url("plymouth-mn", "ranger crew", 100, sold=True)
    assert "availability" not in search_url("plymouth-mn", "ranger crew", 100)


def test_going_price_from_what_sold():
    """11/21: the score measures against what comparable ones sold for, not the typical asking price (which is
    mostly listings that sit). The sold ones' asking prices are learned per family, shrunk toward the category."""
    from app import score
    con = reset([])
    _family(con)                                                        # 12 asking comps of RZR XP 4
    t = db.now()
    sold = lambda i, fam, q, **k: dict(dict(id=f"facebook:s{fam[:3]}{i}", ext_id=f"s{fam[:3]}{i}", title=f"sold {fam} {i}", status="sold", family=fam, category="utv4",
                                            price=int(10000 * q), end_price=int(10000 * q), expected=10000, ended_at=t, year=2015), **k)
    _insert(con, [sold(i, "RZR XP 4", 0.88) for i in range(8)]                    # this family's sold ones asked 12% under typical
            + [sold(i, "General 4", 0.95) for i in range(12)]                     # the rest of the category 5% under
            + [sold(i, "Defender MAX", 0.50, flag_level=2, red_flags='["does not run"]') for i in range(5)]   # non-runners don't count
            + [dict(category="atv", family="Polaris Sportsman", status="sold", price=5000, end_price=5000, expected=10000, ended_at=t,
                    id=f"facebook:a{i}", ext_id=f"a{i}", title=f"atv {i}") for i in range(8)]                    # too few to judge ATVs
            + [dict(id="facebook:me", ext_id="me", title="me", category="utv4", family="RZR XP 4", year=2022, miles=5000, price=11000, listed_at=t - 3600),
               dict(id="facebook:quad", ext_id="quad", title="quad", category="atv", family="Polaris Sportsman", year=2015, price=4000, listed_at=t - 3600)])
    r = score.sell_ratios(con)
    assert r["cat"]["utv4"] == (0.95, 20) and "atv" not in r["cat"], r["cat"]
    fam = (8 * 0.88 + 15 * 0.95) / 23
    assert abs(r["fam"]["RZR XP 4"][0] - fam) < 1e-9 and r["fam"]["General 4"][1] == 12 and "Defender MAX" not in r["fam"], r["fam"]
    assert score.sell_ratio_for(r, "utv4", "Teryx4") == (0.95, 20, "category") and score.sell_ratio_for(r, "atv", "x") == (None, 0, None)
    score.rescore_all(con)
    me = con.execute("SELECT * FROM listings WHERE id = 'facebook:me'").fetchone()
    assert me["sold_basis"] == "family" and me["sold_comps"] == 8 and me["expected_sold"] == int(me["expected"] * fam), dict(me)
    assert abs(me["deal_pct"] - (me["expected_sold"] - 11000) / me["expected_sold"]) < 1e-9             # measured against the going price
    assert "what these sell for" in me["reasons"] and "ones that sold were asking about 7% under" in me["offer_notes"], (me["reasons"], me["offer_notes"])
    assert me["offer_walk"] <= me["expected_sold"]
    quad = con.execute("SELECT * FROM listings WHERE id = 'facebook:quad'").fetchone()
    assert quad["expected_sold"] is None and quad["sold_basis"] is None, dict(quad)                     # too few sold: typical asking is the yardstick
    # the scale: priced like the ones that sell = 50, 8% under = 60 "Good", 20% under = 75 "Great"; typical asking is below 50
    row = {"id": "x", "category": "utv4", "family": "RZR XP 4", "year": 2022, "price": 9000, "is_new": 0, "strike_price": None,
           "first_price": None, "motivated": 0, "is_dealer": 0, "seller_type": None, "red_flags": "[]", "miles": None, "hours": None}
    sc = lambda price: score.score(dict(row, price=price), 10000, 30, True, sold_typical=9000)[0]
    assert (sc(9000), sc(8280), sc(7200), sc(10000)) == (50, 60, 75, 36), (sc(9000), sc(8280), sc(7200), sc(10000))
    assert sc(5400) < sc(6100) and "too good" in score.score(dict(row, price=5400), 10000, 30, True, sold_typical=9000)[2][0]


def test_recheck_order_what_jon_sees_then_suspects():
    """11/15: two Great cards Jon opened were gone (removed / sold). Buy-box and Great cards whose last
    confirmation (search sighting or page read) is getting old are re-checked first, oldest first."""
    t = db.now()
    base = {"detail_fetched": 1, "last_checked": t - 30 * 3600, "last_seen": t - 30 * 3600, "price": 10000}
    con = reset([dict(base, id="facebook:plain", ext_id="plain", score=40),
                 dict(base, id="facebook:great-older", ext_id="great-older", score=78, category="sled", last_seen=t - 40 * 3600, last_checked=t - 40 * 3600),
                 dict(base, id="facebook:great", ext_id="great", score=90, category="sled"),
                 dict(base, id="facebook:box", ext_id="box", score=65, category="utv4", family="RZR XP 4"),
                 dict(base, id="facebook:box-seen", ext_id="box-seen", score=95, category="utv4", family="RZR XP 4", last_seen=t - 600),
                 dict(base, id="facebook:sled-good", ext_id="sled-good", score=65, category="sled"),
                 dict(base, id="facebook:suspect", ext_id="suspect", score=30, detail_misses=1),
                 # unseen for 30 days: the dashboard already hides it, so it does not go ahead of cards on screen
                 dict(base, id="facebook:box-hidden", ext_id="box-hidden", score=70, category="utv4", family="RZR XP 4",
                      last_seen=t - 30 * 86400, last_checked=t - 30 * 86400),
                 dict(base, id="facebook:box-hidden-starred", ext_id="box-hidden-starred", score=70, category="utv4", family="RZR XP 4",
                      last_seen=t - 30 * 86400, last_checked=t - 20 * 3600, starred=1)])
    con.execute("UPDATE settings SET value = ? WHERE key = 'alert_rules'", (json.dumps({"utv4": {"enabled": True}, "sled": {"enabled": False}}),)); con.commit()
    shown = [r["id"] for r in scan.shown_candidates(con, 10)]
    assert "facebook:box-hidden" not in shown and "facebook:box-hidden-starred" in shown, shown
    shown.remove("facebook:box-hidden-starred")
    # the buy box first; then Great cards anywhere, oldest confirmation first; a search 10 min ago is confirmation
    assert shown == ["facebook:box", "facebook:great-older", "facebook:great"], shown
    ids = [r["id"] for r in scan.recheck_candidates(con)]
    # 11/21: what Jon sees goes first; listings that failed to load once follow (they used to take 20 slots a scan)
    ids = [i for i in ids if i != "facebook:box-hidden-starred"]       # starred ones are re-checked every scan anyway
    assert ids[:4] == ["facebook:box", "facebook:great-older", "facebook:great", "facebook:suspect"], ids


def test_one_card_for_a_listing_posted_twice():
    """11/21: one trailer, cross-posted, filled two of the 13 cards in the trailer box. Same title + price + year +
    length and (the other site or the same town) is one card with "Posted 2x"; a copy Jon touched always stays."""
    base = dict(category="trailer", family="Open utility (rails / mesh sides)", title="Heavy-Duty Dual-Axle Flatbed Utility Trailer",
                price=1000, len_ft=14, score=73, location="Mora, MN", year=None)
    con = reset([dict(base, id="facebook:a", ext_id="a"),
                 dict(base, id="facebook:b", ext_id="b", last_seen=db.now() + 5),                 # same town: the same ad again
                 dict(base, id="craigslist:c", ext_id="c", source="craigslist", location="Hinckley"),  # the other site
                 dict(base, id="facebook:d", ext_id="d", location="Duluth, MN"),                   # another town: another trailer
                 dict(base, id="facebook:e", ext_id="e", price=1100),                               # another price
                 dict(base, id="facebook:f", ext_id="f", starred=1),                                # Jon starred this copy
                 dict(base, id="facebook:g", ext_id="g", len_ft=18)])                               # another size
    got = {d["id"]: d for d in client().get("/api/listings").json()}
    assert set(got) == {"facebook:f", "facebook:d", "facebook:e", "facebook:g"}, sorted(got)
    assert got["facebook:f"]["posted"] == 4 and "posted" not in got["facebook:d"], got["facebook:f"]
    con.execute("UPDATE listings SET starred = 0 WHERE id = 'facebook:f'")
    con.execute("INSERT OR REPLACE INTO settings(key, value) VALUES ('listings_rev', 'unstarred')")       # the feed is cached per revision
    con.commit()
    got = {d["id"]: d for d in client().get("/api/listings").json()}
    assert "facebook:b" in got and got["facebook:b"]["posted"] == 4 and "facebook:f" not in got, sorted(got)   # the freshest sighting
    # 11/27: the page merges copies itself and keeps them in `copies` (a list) - the feed's count must not share that name
    from app import web
    page = open(os.path.join(os.path.dirname(web.__file__), "static", "index.html")).read()
    assert "keep.copies = rest" in page and "function postedChip" in page and "d.posted" in page


def test_card_shows_the_model_and_a_trailer_that_comes_with_it():
    """11/27: the card says what the site takes the machine to be ("Priced as Polaris Ranger Crew 1000" under a title
    like "2022 1000 crew"), and a machine sold with its trailer is tagged and can be filtered - Jon needs both."""
    con = reset([dict(title="2022 1000 crew", family="Ranger Crew 1000", make="Polaris", equipment='["cab", "trailer"]'),
                 dict(id="facebook:1", ext_id="1", title="2021 General", family="General 4", make="Polaris", equipment='["winch"]'),
                 dict(id="facebook:2", ext_id="2", category="trailer", family="Open utility (rails / mesh sides)", title="16 ft trailer",
                      equipment='["trailer"]')])
    got = {d["id"]: d for d in client().get("/api/listings").json()}
    assert got["facebook:0"]["with_trailer"] == 1 and got["facebook:0"]["make"] == "Polaris" and got["facebook:0"]["family"] == "Ranger Crew 1000"
    assert "with_trailer" not in got["facebook:1"] and "with_trailer" not in got["facebook:2"]
    from app import web
    page = open(os.path.join(os.path.dirname(web.__file__), "static", "index.html")).read()
    for needle in ("function modelLine", "Priced as ", 'id="f-trailer"', "d.with_trailer", "Trailer included"):
        assert needle in page, needle
    # 11/27, the layout Jon picked: what is new first, pending ones in a bar at the end of the section
    for needle in ("function newStrip", "New since you last looked", "function pendBar", "Pending or may be sold", 'data-strip="seen"',
                   "const changedSince", "strip + html"):
        assert needle in page, needle
    # ... and the feed carries what the strip needs before a card's details load
    assert {"first_seen", "cut_at", "score", "status", "detail_misses", "family", "make"} <= set(web.LIGHT)


def test_gone_button():
    from fastapi.testclient import TestClient
    from app import web
    con = reset([{}])
    client().post("/api/listing/facebook:0", json={"gone": True})
    r = db.connect().execute("SELECT status, ended_at FROM listings").fetchone()
    assert r["status"] == "gone" and r["ended_at"], dict(r)


def test_parse_coerces_odd_llm_output():
    from app import parse as P
    class R:   # fake httpx response
        def __init__(self, body): self._b = body
        def raise_for_status(self): pass
        def json(self): return {"response": self._b}
    class H:
        def __init__(self, body): self.body = body
        async def post(self, *a, **k): return R(self.body)
    row = {"source": "facebook", "title": "t", "price": 1, "location": None, "seller_type": None, "description": ""}
    odd = json.dumps({"category": "utv4", "relevant": True, "family": "RZR XP 4", "trim": ["Premium", "EPS"],
                      "model": 2022, "extras": "winch", "red_flags": None, "summary": ["a", "b"]})
    p = asyncio.run(P.parse(H(odd), row))
    assert p["trim"] == "Premium, EPS" and p["model"] == "2022" and p["extras"] == '["winch"]' and p["summary"] == "a, b", p
    assert asyncio.run(P.parse(H("null"), row)) is None and asyncio.run(P.parse(H('"str"'), row)) is None


def test_parse_think_level_follows_the_model():
    from app import parse as P
    assert P.think_for("qwen4:35b-a3b-64k") == "low"                       # Qwen4 reads ads better with a little thinking
    assert P.think_for("qwen3.8:27b-64k") is False and P.think_for("gemma4:26b-64k") is False
    assert P.think_for("qwen4:35b-a3b-64k", "off") is False and P.think_for("qwen3.8:27b-64k", "high") == "high"
    assert P.think_for("qwen4:35b-a3b-64k", "nonsense") == "low" and P.think_for("qwen3.8:27b-64k", "") is False
    class R:
        def raise_for_status(self): pass
        def json(self): return {"response": json.dumps({"category": "utv4", "relevant": True})}
    class H:
        async def post(self, *a, **k): self.sent = k["json"]; return R()
    h = H()
    asyncio.run(P.parse(h, {"source": "facebook", "title": "t", "price": 1, "location": None, "seller_type": None, "description": ""}))
    assert h.sent["think"] == P.THINK and h.sent["format"] == "json", h.sent


def test_search_hit_resets_misses_and_user_gone_sticks():
    con = reset([{"detail_fetched": 1, "detail_misses": 2, "status": "gone"},
                 {"id": "facebook:1", "ext_id": "1", "status": "gone", "user_gone": 1}])
    item = {"ext_id": "0", "url": "u", "title": "t0", "price": 10000, "status": "active"}
    assert scan.upsert(con, "facebook", item) is False
    r = con.execute("SELECT status, detail_misses FROM listings WHERE id='facebook:0'").fetchone()
    assert (r["status"], r["detail_misses"]) == ("active", 0), dict(r)
    scan.upsert(con, "facebook", dict(item, ext_id="1", title="t1"))
    assert con.execute("SELECT status FROM listings WHERE id='facebook:1'").fetchone()[0] == "gone"
    con.commit()


def test_never_fetched_listing_is_not_marked_gone_by_misses():
    con = reset([{"detail_fetched": 0}])
    for _ in range(scan.MAX_DETAIL_MISSES):
        scan.record_miss(con, "facebook:0")
    r = con.execute("SELECT status, detail_fetched FROM listings").fetchone()
    assert (r["status"], r["detail_fetched"]) == ("active", 1), dict(r)     # parse from the title, still live
    con.commit()


def test_caption_survives_null_price_and_long_text():
    con = reset([{"price": None, "summary": "x" * 2000, "reasons": json.dumps(["y" * 500])}])
    cap = notify.listing_caption(con.execute("SELECT * FROM listings").fetchone())
    assert "no price listed" in cap and len(cap) <= 1024 and cap.rstrip().endswith("Dashboard</a>"), (len(cap), cap[-80:])


def test_days_to_sell_ignores_sold_pull_rows():
    from app import score
    t = db.now()
    rows = [{"id": f"facebook:a{i}", "ext_id": f"a{i}", "status": "gone", "listed_at": t - 10 * 86400,
             "ended_at": t, "end_price": 1, "seen_active": 1} for i in range(5)]
    rows += [{"id": f"facebook:s{i}", "ext_id": f"s{i}", "status": "sold", "listed_at": t - 90 * 86400,
              "ended_at": t, "end_price": 1, "seen_active": 0} for i in range(5)]
    con = reset(rows)
    assert 9.5 < score.days_to_sell(con)["RZR XP 4"] < 10.5


def test_settings_validation():
    from fastapi.testclient import TestClient
    from app import web
    reset([])
    c = client()
    assert c.put("/api/settings", json={"home_lat": "45.04 -93.49"}).status_code == 400
    assert c.put("/api/settings", json={"radius_mi": ""}).status_code == 400
    assert c.put("/api/settings", json={"alert_rules": "x"}).status_code == 400
    assert c.put("/api/settings", json={"radius_mi": "150", "home_lat": "45.1", "home_lon": "-93.5"}).status_code == 200
    assert c.post("/api/appraise", json={"category": "utv4", "family": "RZR XP 4", "year": "abc"}).status_code == 400


def test_gate_default_deny_and_csrf():
    from fastapi.testclient import TestClient
    from app import web
    reset([])
    from fastapi.testclient import TestClient
    from app import web
    c = TestClient(web.app)
    assert c.get("/api/status", headers={"x-real-ip": "8.8.8.8"}).status_code == 403
    assert c.get("/api/status", headers={"x-real-ip": "10.10.10.50"}).status_code == 200
    assert c.post("/api/scan", headers={"x-real-ip": "10.10.10.50", "sec-fetch-site": "cross-site"}).status_code == 403


def test_notes_and_search():
    con = reset([{"description": "comes with a Warn winch and Boss plow", "summary": "clean unit"},
                 {"id": "facebook:1", "ext_id": "1", "title": "other", "description": "nothing special"}])
    c = client()
    assert c.post("/api/listing/facebook:1", json={"notes": "  messaged seller  "}).status_code == 200
    assert db.connect().execute("SELECT notes FROM listings WHERE id='facebook:1'").fetchone()[0] == "messaged seller"
    assert c.get("/api/search?q=boss plow").json() == ["facebook:0"]
    assert c.get("/api/search?q=messaged").json() == ["facebook:1"]
    assert c.get("/api/search?q=x").json() == []                       # too short
    assert c.post("/api/listing/facebook:1", json={"notes": ""}).status_code == 200
    assert db.connect().execute("SELECT notes FROM listings WHERE id='facebook:1'").fetchone()[0] is None


def test_digest_builds():
    from app import digest
    t = db.now()
    con = reset([{"score": 82, "price": 12000, "expected": 16000, "first_seen": t - 3600, "location": "Anoka, MN"},
                 {"id": "facebook:w", "ext_id": "w", "starred": 1, "price": 9000, "first_price": 10000, "status": "pending"},
                 {"id": "facebook:d", "ext_id": "d", "score": 90, "price": 5000, "first_seen": t - 3600, "is_dealer": 1},
                 # sold and already told about: off the list; removed but the watch alert hasn't gone out yet: still on
                 {"id": "facebook:s", "ext_id": "s", "starred": 1, "title": "Told Sold Sled", "price": 4000,
                  "status": "sold", "watch_status": "sold"},
                 {"id": "facebook:g", "ext_id": "g", "starred": 1, "title": "Untold Gone Quad", "price": 3000,
                  "status": "gone", "watch_status": "active"}])
    text = digest.build(con)
    assert "Told Sold Sled" not in text and "Untold Gone Quad" in text and "removed" in text, text
    assert "4-seat UTVs" in text and "$12,000" in text and "typical ~$16,000" in text, text
    assert "Watching (2)" in text and "(was $10,000)" in text and "PENDING" in text, text
    assert "facebook:d" not in text and "$5,000" not in text            # dealers don't make the digest


def _insert(con, rows):
    t = db.now()
    for i, r in enumerate(rows):
        base = dict(id=f"facebook:k{i}", source="facebook", ext_id=f"k{i}", url="u", title=f"c{i}", first_seen=t, last_seen=t,
                    status="active", parsed=1, relevant=1, is_new=0, red_flags="[]", reasons="[]")
        base.update(r)
        _says_4_seats(base)
        con.execute(f"INSERT INTO listings({','.join(base)}) VALUES ({','.join('?' * len(base))})", list(base.values()))
    con.commit()


def test_jet_ski_pair_priced_per_ski_with_one_trailer():
    from app import score
    con = reset([])
    fam = "Sea-Doo GTI/GTS"
    _insert(con, [dict(category="pwc", family=fam, year=2021, price=9000, units=1) for _ in range(5)]
            + [dict(category="pwc", family=fam, year=2021, price=18000, units=2)])       # a pair: $9,000 each
    comps = score._comps(con)
    assert all(c.price == 9000 for c in comps[fam]), comps
    eff = {"pwc": {"trailer": 900}}
    row = {"id": "x", "family": fam, "year": 2021, "category": "pwc", "hours": None, "miles": None}
    pair = score.expected_price(dict(row, units=2, equipment='["trailer"]'), comps, eff)
    assert pair[0] == 2 * 9000 + 900 and "2 machines" in pair[3], pair
    one = score.expected_price(dict(row, units=1, equipment='["trailer"]'), comps, eff)
    assert one[0] == 9900, one


def test_sleds_compared_on_track_length():
    from app import score
    con = reset([])
    fam = "Polaris Indy/Switchback/Rush (trail/crossover)"
    _insert(con, [dict(category="sled", family=fam, year=2020, price=8000, track_in=129) for _ in range(4)]
            + [dict(category="sled", family=fam, year=2020, price=12000, track_in=146) for _ in range(4)])
    comps = score._comps(con)
    row = {"id": "x", "family": fam, "year": 2020, "category": "sled", "miles": None, "hours": None, "equipment": "[]"}
    assert score.expected_price(dict(row, track_in=129), comps)[0] == 8000
    assert score.expected_price(dict(row, track_in=146), comps)[0] == 12000


def test_sub_models_compared_with_their_own():
    """An HD9 is priced from HD9s, a Ranger 1000 non-XP from non-XPs, a Sportsman 450 from 450s - not the family."""
    from app import score
    from app.variant import variant
    v = lambda **k: variant(dict(category="utv4", family="Ranger Crew 1000", **k))
    assert v(title="2022 Polaris Ranger Crew XP 1000 Premium", cc=999) == "1000 XP"
    assert v(title="2023 Ranger Crew 1000 NorthStar", cc=1000) == "1000 XP"
    assert v(title="2022 1000 crew", cc=1000) == "1000 non-XP"
    assert v(title="2016 Ranger Crew 900", cc=None) == "850-900 class"
    assert v(title="2019 Ranger Crew diesel", cc=1028) == "diesel"
    assert v(title="Polaris Ranger Crew, 900 miles, $1000 off", cc=None) is None      # miles / dollars are not engine sizes
    assert variant(dict(category="utv4", family="Defender MAX", title="2024 Defender MAX XT HD9", cc=976)) == "HD9"
    assert variant(dict(category="utv2", family="Defender (2-seat)", title="Defender hd 7", cc=None)) == "HD5-HD8"
    assert variant(dict(category="utv4", family="Defender MAX", title="Defender MAX XT", cc=976)) is None
    assert variant(dict(category="atv", family="Polaris Sportsman", title="Sportsman", cc=570)) == "570 class"
    assert variant(dict(category="sled", family="x", title="Indy 850", cc=850)) is None

    con = reset([])
    fam = "Defender MAX"
    _insert(con, [dict(category="utv4", family=fam, year=2023, price=24000, title=f"Defender MAX HD10 XT {i}") for i in range(12)]
            + [dict(category="utv4", family=fam, year=2023, price=17000, title=f"Defender MAX HD9 DPS {i}") for i in range(8)]
            + [dict(category="utv4", family=fam, year=2023, price=14000, title=f"Defender MAX HD7 {i}") for i in range(3)])
    comps = score._comps(con)
    row = {"id": "x", "family": fam, "year": 2023, "category": "utv4", "miles": None, "hours": None, "equipment": "[]", "price": 16000,
           "is_new": 0, "strike_price": None, "first_price": None, "motivated": 0, "is_dealer": 0, "seller_type": None, "red_flags": "[]"}
    tr = {}
    hd9 = score.expected_price(dict(row, title="2023 Can-Am Defender MAX HD9"), comps, None, tr)
    assert hd9[0] == 17000 and hd9[1] == 8 and "only HD9 models" in tr["method"], (hd9, tr["method"])
    assert score.expected_price(dict(row, title="2023 Can-Am Defender MAX HD10"), comps)[0] == 24000
    # the ad doesn't say which: whole family, as before
    assert score.expected_price(dict(row, title="2023 Can-Am Defender MAX"), comps)[0] == 24000
    # a known sub-model with too few comps of its own: whole family, flagged, and the score trusts the discount less
    hd7 = score.expected_price(dict(row, title="2023 Defender MAX HD7"), comps)
    assert hd7[0] == 24000 and score.MIXED_NOTE in hd7[3], hd7
    plain = score.score(dict(row, year=2023), 24000, 23)
    mixed = score.score(dict(row, year=2023), 24000, 23, mixed=True)
    assert mixed[0] < plain[0] and any("exact model" in x for x in mixed[2]), (plain, mixed)


def test_round2_reposts_trims_families_series():
    from app import score, equipment
    from app.categories import fix_family
    from app.variant import variant
    # one machine posted three times (new titles, a price cut) is one comp - the latest - and never prices itself
    con = reset([])
    fam, t = "Defender MAX", db.now()
    same = dict(category="utv4", family=fam, year=2021, miles=7100, location="Parnell, IA")
    _insert(con, [dict(same, price=22500, title="2021 CanAm defender max", last_seen=t - 9000),
                  dict(same, price=21000, title="2021 CAN-AM DEFENDER MAX - price drop", last_seen=t),
                  dict(same, price=21500, title="CAN-AM DEFENDER MAX", last_seen=t - 5000),
                  dict(category="utv4", family=fam, year=2021, miles=7100, location="Ely, MN", price=19000, title="another one")])
    comps = score._comps(con)[fam]
    assert sorted(c.price for c in comps) == [19000, 21000], comps
    me = dict(same, id="facebook:new", title="2021 defender max reposted again", price=20500, equipment="[]", hours=None)
    tr = {}
    score.expected_price(me, {fam: comps * 3}, None, tr)
    assert all(c["price"] == 19000 for c in tr["comps"]), tr["comps"]
    # Defender Limited = factory cab, heat and A/C even when the ad doesn't say so; A/C alone implies the cab
    row = lambda **k: dict(dict(category="utv4", family=fam, title="", description="", extras="[]", summary="", trim=None), **k)
    assert equipment.detect(row(title="2021 Can-Am Defender MAX Limited")) == ["cab", "heat", "ac"]
    assert equipment.detect(row(title="2022 Defender MAX XT", description="ice cold a/c")) == ["cab", "heat", "ac"]
    assert equipment.detect(row(title="2022 Defender MAX Lone Star")) == ["top_trim"]
    assert equipment.detect(row(family="Ranger Crew 1000", title="Ranger Crew limited edition")) == []
    assert variant(row(title="Defender MAX Limited")) == "HD10"
    # families the title or the year rule out
    assert fix_family("Maverick X3 MAX", 2024, "2024 Can am maverick r 4 max") == "Maverick R MAX"
    assert fix_family("Maverick X3 MAX", 2021, "Maverick X3 X RS Turbo RR") == "Maverick X3 MAX"
    assert fix_family("RZR Pro R 4", 2025, "2025 Polaris rzr pro s 4") == "RZR Turbo R 4"
    assert fix_family("RZR Turbo R 4", 2019, "2019 rzr turbo s 4") == "RZR XP 4"
    assert fix_family("Maverick MAX (2014-2016, pre-X3)", 2023, "2023 Can Am Max Hd 7") is None
    assert fix_family("Ranger Crew 1000", 2012, "ranger crew 800") == "Ranger Crew 1000"
    # the title names a different brand than the family (11/15: a Can-Am XT 700 filed as a Honda Pioneer)
    assert fix_family("Pioneer 1000/700/520 (2-seat)", 2023, "2023 Can am xt 700") is None
    assert fix_family("Pioneer 700-4", None, "Can Am 700 Maxx") is None
    assert fix_family("Pioneer 1000/700/520 (2-seat)", 2020, "2020 Honda Pioneer 700") == "Pioneer 1000/700/520 (2-seat)"
    assert fix_family("Pioneer 1000/700/520 (2-seat)", 2020, "Pioneer 700 deluxe") == "Pioneer 1000/700/520 (2-seat)"
    assert fix_family("Defender MAX", 2022, "2022 Can-Am Defender MAX Limited") == "Defender MAX"
    assert fix_family("Other 4-seat UTV", 2021, "2021 Polaris thing") == "Other 4-seat UTV"
    # mower series, jet ski engine class, budget brands
    assert variant(dict(category="mower", family="Scag", title="Scag Cheetah 61")) == "Cheetah"
    assert variant(dict(category="mower", family="Bad Boy", title="Bad Boy MZ Magnum 54")) == "MZ"
    assert variant(dict(category="mower", family="Scag", title="Scag 52 zero turn")) is None
    assert variant(dict(category="pwc", family="Yamaha VX", title="VX 110 Deluxe", cc=1052)) == "1000-1100cc"
    assert variant(dict(category="pwc", family="Yamaha VX", title="VX 110 Deluxe", cc=None)) is None
    assert variant(dict(category="utv4", family="Other 4-seat UTV", title="2021 Vitacci Predator 400 XL", cc=400)) == "budget brand"
    # a trailer with no size in the ad gets no typical price
    con = reset([])
    _insert(con, [dict(category="trailer", family="Enclosed cargo", price=5000 + 100 * i, len_ft=12 + i, title=f"t{i}") for i in range(8)])
    tr = {}
    got = score.expected_price({"id": "x", "category": "trailer", "family": "Enclosed cargo", "len_ft": None, "year": None}, score._comps(con), None, tr)
    assert got[0] is None and "size" in tr["method"], (got, tr)


def test_failed_request_never_keeps_the_database_locked():
    """11/11: clearing a stage raised mid-write and the dashboard kept SQLite's write lock until it was restarted."""
    import sqlite3
    from fastapi.testclient import TestClient
    from app import web, score
    reset([{"id": "facebook:0", "ext_id": "0", "category": "utv4", "price": 10000}])
    c = TestClient(web.app, headers={"x-real-ip": "10.10.10.50"}, raise_server_exceptions=False)
    # clearing a stage works and keeps the star
    assert c.post("/api/listing/facebook:0", json={"stage": "contacted"}).status_code == 200
    assert c.post("/api/listing/facebook:0", json={"stage": None}).status_code == 200
    r = db.connect().execute("SELECT stage, starred FROM listings WHERE id = 'facebook:0'").fetchone()
    assert (r["stage"], r["starred"]) == (None, 1), tuple(r)
    # a handler that blows up after writing: the request's connection is rolled back and closed
    real = score.mark_ended
    score.mark_ended = lambda con: (_ for _ in ()).throw(RuntimeError("boom"))
    try:
        assert c.post("/api/listing/facebook:0", json={"gone": True}).status_code == 500
    finally:
        score.mark_ended = real
    other = sqlite3.connect(db.DB_PATH, timeout=1)
    other.execute("UPDATE listings SET notes = 'still writable' WHERE id = 'facebook:0'")      # raises if locked
    other.commit()
    assert db.connect().execute("SELECT status FROM listings WHERE id = 'facebook:0'").fetchone()[0] != "gone"


def test_cloudflare_access_token_is_verified():
    """The tunnel's e-mail header alone is no longer enough: the signed token must check out (enforce mode)."""
    import time as _t
    import jwt
    from cryptography.hazmat.primitives.asymmetric import rsa
    from fastapi.testclient import TestClient
    from app import web
    reset([])
    key, other = (rsa.generate_private_key(public_exponent=65537, key_size=2048) for _ in range(2))
    iss = "https://team.cloudflareaccess.com"
    tok = lambda k=key, **c: jwt.encode({"email": "me@example.com", "iss": iss, "aud": ["app1"], "exp": int(_t.time()) + 600, **c}, k, algorithm="RS256")
    old = (web.CF_TEAM, web.CF_AUD, web.CF_MODE, web._signing_key, web.ALLOWED, web._access_log)
    web.CF_TEAM, web.CF_AUD, web.CF_MODE, web.ALLOWED = "team", "app1", "enforce", {"me@example.com"}
    web._signing_key, web._access_log = (lambda t: key.public_key()), (lambda what: None)
    try:
        c = TestClient(web.app)
        get = lambda token, email="me@example.com": c.get("/api/status", headers={
            "x-real-ip": "10.10.10.5", "cf-access-authenticated-user-email": email,
            **({"cf-access-jwt-assertion": token} if token else {})}).status_code
        assert get(tok()) == 200
        assert get(None) == 403                                   # header only: what used to be trusted
        assert get(tok(other)) == 403                             # signed by someone else
        assert get(tok(exp=int(_t.time()) - 60)) == 403           # expired
        assert get(tok(iss="https://evil.cloudflareaccess.com")) == 403
        assert get(tok(aud=["another-app"])) == 403               # a token for a different Access app
        assert get(tok(email="stranger@example.com")) == 403      # valid token, different person than the header
        web.CF_MODE = "log"
        assert get(None) == 200                                   # log mode never blocks
        web.CF_TEAM = ""
        assert get(None) == 200                                   # not configured: old behaviour
        assert TestClient(web.app).get("/api/status", headers={"x-real-ip": "10.10.10.50"}).status_code == 200      # LAN
    finally:
        web.CF_TEAM, web.CF_AUD, web.CF_MODE, web._signing_key, web.ALLOWED, web._access_log = old


def test_why_panel_and_big_sorts_need_no_temp_directory():
    """11/14: with the system read-only the dashboard could not write SQLite temp files, and "Why $X?" answered 500."""
    from app import score
    con = reset([])
    assert db.connect().execute("PRAGMA temp_store").fetchone()[0] == 2          # 2 = memory
    fam = "RZR XP 4"
    _insert(con, [dict(category="utv4", family=fam, year=2021, price=15000 + 100 * i, title=f"rzr xp 4 number {i}") for i in range(8)])
    lid = con.execute("SELECT id FROM listings LIMIT 1").fetchone()[0]
    score.rescore_all(con)
    r = client().get(f"/api/listing/{lid}/why")
    assert r.status_code == 200 and r.json()["asking"]["comps"], r.text[:200]


def test_review_1114_age_flags_alert_age_and_tractors():
    from unittest.mock import AsyncMock, patch
    from app import score, flags
    from app.categories import is_lawn_tractor
    # --- red-flag levels
    L = lambda f, c="atv", heavy=False: flags.LABEL[flags.level(f, c, heavy)]
    assert [L(f) for f in ("does not run", "needs engine work", "salvage title", "sitting for 3 years", "needs work",
                           "price listed is down payment")] == ["problem"] * 6
    assert [L(f) for f in ("needs new battery", "cracked windshield", "brakes need work", "torn seat", "rebuilt engine",
                           "no title", "some flag nobody wrote a rule for")] == ["note"] * 7
    assert [L(f) for f in ("sold as-is", "no warranty", "no heat or ac", "no trailer included", "high mileage (9,000 miles)")] == ["noise"] * 5
    assert L("no title", "trailer", heavy=True) == "problem" and L("bill of sale only", "trailer", heavy=False) == "note"
    assert flags.heavy_trailer({"category": "trailer", "gvwr_lb": 7000, "axles": None, "len_ft": None})
    assert not flags.heavy_trailer({"category": "trailer", "gvwr_lb": 2990, "axles": 1, "len_ft": 10})
    # Minnesota titles trailers over 4,000 lb gross: a stated rating decides; else tandem = over, single = under
    assert not flags.heavy_trailer({"category": "trailer", "gvwr_lb": 3500, "axles": 2, "len_ft": 18})
    assert not flags.heavy_trailer({"category": "trailer", "gvwr_lb": None, "axles": 1, "len_ft": 16})
    assert flags.heavy_trailer({"category": "trailer", "gvwr_lb": None, "axles": 2, "len_ft": 14})
    assert flags.heavy_trailer({"category": "trailer", "gvwr_lb": None, "axles": None, "len_ft": 18})
    assert not flags.heavy_trailer({"category": "atv", "gvwr_lb": 9000, "axles": 2, "len_ft": 20})
    # --- score: only problems cost points and cap; the part above "normal" fades with weeks on the market
    row = {"id": "x", "category": "utv4", "family": "RZR XP 4", "year": 2022, "price": 16000, "is_new": 0, "strike_price": None,
           "first_price": None, "motivated": 0, "is_dealer": 0, "seller_type": None, "red_flags": "[]", "miles": None, "hours": None}
    fresh = score.score(row, 20000, 30, True, days_listed=3)[0]
    assert fresh == 75                                                                    # 20% under = Great
    assert score.score(dict(row, red_flags='["sold as-is", "needs new battery"]'), 20000, 30, True, days_listed=3)[0] == fresh
    bad = score.score(dict(row, red_flags='["does not run"]'), 20000, 30, True, days_listed=3)
    assert bad[0] == fresh - 15 and "red flags: does not run" in bad[2], bad
    old = score.score(row, 20000, 30, True, days_listed=120)
    assert old[0] == 65 and any("listed 120 days" in r for r in old[2]), old            # 50 + 25 * 0.6
    assert score.age_factor("utv4", 180) == 0.6 and score.age_factor("utv4", 470) < 0.4   # many months up: fades further
    assert score.score(row, 20000, 30, True, days_listed=21)[0] == fresh                  # inside the grace period
    assert score.score(dict(row, price=22000), 20000, 30, True, days_listed=200)[0] == score.score(dict(row, price=22000), 20000, 30, True)[0]
    assert score.age_factor("trailer", 45) == 0.4 and score.age_factor("trailer", 7) == 1.0 and 0.4 < score.age_factor("trailer", 20) < 1
    # --- small issues are priced into "typical" from what such listings ask
    eff = score.issue_effects({"atv": {0: [0.0] * 40, 1: [math.log(0.88)] * 30, 2: [math.log(0.70)] * 30}, "utv": {0: [0.0] * 5}})
    assert -0.12 < eff["atv"]["one"] < -0.08 and -0.30 < eff["atv"]["two"] < -0.20, eff
    assert all(abs(eff["utv"][k] - score.NOTE_PRIOR[k]) < 1e-9 for k in ("one", "two")), eff     # too little data: the prior
    con = reset([])
    fam, t = "RZR XP 4", db.now()
    _insert(con, [dict(category="utv4", family=fam, year=2022, price=20000, title=f"rzr xp 4 clean {i}", listed_at=t - 3600) for i in range(9)]
            + [dict(id="facebook:note", ext_id="note", category="utv4", family=fam, year=2022, price=14000, title="rzr xp 4 needs battery",
                    red_flags='["needs new battery"]', listed_at=t - 3600),
               dict(id="facebook:dead", ext_id="dead", category="utv4", family=fam, year=2022, price=9000, title="rzr xp 4 non runner",
                    red_flags='["does not run"]', listed_at=t - 3600),
               dict(id="facebook:stale", ext_id="stale", category="utv4", family=fam, year=2022, price=14000, title="rzr xp 4 sat all summer",
                    listed_at=t - 150 * 86400),
               dict(id="facebook:cut", ext_id="cut", category="utv4", family=fam, year=2022, price=14000, title="rzr xp 4 just reduced",
                    listed_at=t - 150 * 86400, cut_at=t - 2 * 86400)])
    score.rescore_all(con)
    got = {r["id"]: r for r in con.execute("SELECT id, expected, score, usage_note, flag_level, reasons FROM listings")}
    assert got["facebook:note"]["flag_level"] == 1 and got["facebook:dead"]["flag_level"] == 2 and got["facebook:k0"]["flag_level"] == 0
    assert got["facebook:note"]["expected"] == 19000 and "known issues (needs new battery)" in got["facebook:note"]["usage_note"], dict(got["facebook:note"])
    assert got["facebook:dead"]["score"] <= 70 and got["facebook:stale"]["expected"] == 20000
    assert got["facebook:cut"]["score"] > got["facebook:stale"]["score"] + 8, (got["facebook:cut"]["score"], got["facebook:stale"]["score"])
    assert all(c.id not in ("facebook:note", "facebook:dead") for c in score._comps(con)[fam])        # flagged ones are not comps
    # --- instant alerts: only fresh listings or fresh price cuts
    con.execute("UPDATE settings SET value = ? WHERE key = 'alert_rules'", (json.dumps({"utv4": {"enabled": True, "min_score": "60"}}),))
    con.execute("INSERT OR REPLACE INTO settings(key, value) VALUES ('alert_max_age_days', '7')")
    con.execute("UPDATE listings SET score = 80, backlog = 0 WHERE id IN ('facebook:stale', 'facebook:cut', 'facebook:note')"); con.commit()
    sent = []

    async def fake_send(http, r, header=None, ask=True):
        sent.append(r["id"]); return True
    with patch.object(scan.notify, "send_listing", fake_send), patch.object(scan.notify, "enabled", lambda: True):
        asyncio.run(scan.send_alerts(con, None, db.settings(con)))
    assert "facebook:cut" in sent and "facebook:note" in sent and "facebook:stale" not in sent, sent
    why = [r["reason"] for r in con.execute("SELECT reason FROM alert_activity WHERE listing_id = 'facebook:stale'")]
    assert any("over 7 days" in w for w in why), why
    # --- price cuts restart the clock
    scan.set_price(con, "facebook:stale", 14000, 13000); con.commit()
    assert con.execute("SELECT cut_at FROM listings WHERE id = 'facebook:stale'").fetchone()[0] >= t
    scan.set_price(con, "facebook:k0", 20000, 19900); con.commit()                           # a $100 trim is not a cut
    assert con.execute("SELECT cut_at FROM listings WHERE id = 'facebook:k0'").fetchone()[0] is None
    # --- lawn tractors are not zero-turns
    assert is_lawn_tractor("John Deere X350 42 in") and is_lawn_tractor("2023 Cub Cadet XT1 LT46") and is_lawn_tractor("Husqvarna YTH2348 lawn tractor")
    assert not is_lawn_tractor("John Deere Z345R zero turn") and not is_lawn_tractor("Cub Cadet ZT1 50") and not is_lawn_tractor("Exmark Lazer Z riding mower")
    assert not is_lawn_tractor("Toro TimeCutter 4225") and not is_lawn_tractor("Scag Tiger Cat II 61")
    # --- scorecard: UTVs are judged over 14 days, the rest over 3
    con = reset([])
    _insert(con, [dict(category="utv4", score=80, listed_at=t - 20 * 86400, first_seen=t - 20 * 86400 + 60, status="sold", ended_at=t - 10 * 86400),
                  dict(category="utv4", score=80, listed_at=t - 5 * 86400, first_seen=t - 5 * 86400 + 60),       # too young for 14 days
                  dict(category="atv", score=80, listed_at=t - 20 * 86400, first_seen=t - 20 * 86400 + 60, status="sold", ended_at=t - 10 * 86400)])
    top = score.scorecard(con)["buckets"][0]
    assert (top["n"], top["ended"]) == (2, 1), top          # the UTV sold on day 10 counts; the ATV sold too late for its 3 days


# Real titles from the 11/16 hand audit of the 220 best-scoring machines: (category, family the AI chose, year,
# title, AI model text, description, AI seat count) -> (category, family) after categories.resolve.
RESOLVE_CASES = [
    # 11/21 seat audit: "Teryx 4x4" is not a Teryx4; a seller who wants a 2-seater is selling a 4-seater; RMAX2; CFMoto XL; Mule DXT
    (("utv4", "Teryx4", 2012, "Kawasaki Teryx 4x4", "Teryx", "Runs great, new battery.", 2), ("utv2", "Teryx/KRX 1000 (2-seat)")),
    (("utv4", "RZR XP 4", 2024, "2024 Polaris 1000 turbo 181 hp", "RZR Sport 1000",
      "I am just looking to get into a 2 seater as i don't need a 4 seater.", 4), ("utv4", "RZR XP 4")),
    (("utv4", "Wolverine RMAX4", 2023, "2023 Yamaha RMAX2 1000 limited edition", "RMAX 1000", "2380 miles", 4), ("utv2", "Wolverine X2/RMAX2")),
    (("utv2", "CFMoto ZForce/UForce (2-seat)", 2024, "2024 CFMoto uforce 1000 xl", "UForce 1000 XL", "", None), ("utv4", "CFMoto ZForce/UForce 4-seat")),
    (("utv2", "Mule (2-seat)", 2024, "2024 Kawasaki mule pro-dxt diesel utv", "Mule Pro-DXT", "", None), ("utv4", "Mule Pro-FXT")),
    (("utv2", "RZR XP 1000/Turbo (2-seat)", 2016, "2016 Polaris  RZRXP4 turbo", "RZR XP Turbo", "", None), ("utv4", "RZR XP 4")),
    (("atv", "Polaris Sportsman", 2003, "2003 Polaris predator 500cc", "Predator 500", "", None), ("atv", "Other ATV")),
    (("atv", "Polaris Sportsman", 2007, "2007 Polaris fusion 700", "Fusion 700", "", None), ("atv", "Other ATV")),
    (("atv", "Polaris Sportsman", 2000, "2000 Polaris x90", "x90", "", None), ("atv", "Youth ATV (under 150cc)")),
    (("atv", "Yamaha sport (Raptor/Banshee/YFZ)", 2004, "2004 Yamaha Bruin 350 ATV", "Bruin 350", "", None), ("atv", "Other ATV")),
    (("atv", "Honda Foreman/Rubicon", 1998, "1998 Honda fourtrax 300", "Fourtrax 300", "", None), ("atv", "Other ATV")),
    (("atv", "Arctic Cat/Textron Alterra", 2006, "2006 artic cat M7 big bore", "M7", "", None), ("sled", None)),
    (("atv", "Polaris Sportsman", 1999, "'99 Polaris XC 500", "XC 500", "", None), ("sled", None)),
    (("utv2", "Ranger 570/500 (2-seat)", 2015, "Polaris Ace 570", "Ace 570", "", None), ("utv2", None)),
    (("utv2", "RZR XP 1000/Turbo (2-seat)", 2023, "2023 Polaris high lifter xp1000", "High Lifter XP1000", "", 2), ("utv2", "Ranger XP 1000/1500 (2-seat)")),
    (("pwc", "Sea-Doo GTI/GTS", 2023, "2023 sea doo trixx", "Trixx", "", None), ("pwc", "Sea-Doo Spark")),
    (("sled", "Polaris Titan/Voyageur/Widetrak (utility)", 2002, "2002 Polaris Classic 550", "Classic 550", "", None),
     ("sled", "Polaris Indy/Switchback/Rush (trail/crossover)")),
    (("utv4", "Maverick MAX (2014-2016, pre-X3)", 2015, "2015 Can am maverick", "Maverick 1000R", "Runs and drives good", 2),
     ("utv2", "Maverick (2013-2018, pre-X3, 2-seat)")),
    (("utv2", "Commander (2-seat)", 2024, "2024 Can Am Commander XT Max low miles", "Commander XT Max 1000R", "", 4), ("utv4", "Commander MAX")),
    (("utv2", "Ranger XP 1000/1500 (2-seat)", 2022, "2022 Polaris Ranger XP 1000 Crew", "Ranger XP 1000 Crew", "", 5), ("utv4", "Ranger Crew 1000")),
    (("utv2", "RZR XP 1000/Turbo (2-seat)", 2021, "2021 Polaris RZR XP 1000 4 seater", "RZR XP 1000", "", 4), ("utv4", "RZR XP 4")),
    (("utv2", "Pioneer 1000/700/520 (2-seat)", 2023, "2023 Can am xt 700", "XT 700", "", 2), ("utv2", None)),
    # left alone: the ad agrees with the AI, or says nothing either way
    (("utv4", "Maverick X3 MAX", 2019, "2019 CanAm x3", "Maverick X3 XDS Max", "", 4), ("utv4", "Maverick X3 MAX")),
    (("utv4", "Ranger Crew 1000", 2020, "2020 Polaris Ranger", "Ranger 1000 XP", "Runs great", 4), ("utv4", "Ranger Crew 1000")),
    (("utv4", "Defender MAX", 2022, "2022 CanAm Defender HD/10", "Defender HD10", "6 passenger SBS", 6), ("utv4", "Defender MAX")),
    (("utv4", "Pioneer 700-4", 2018, "2018 Honda Pioneer 700-4", "Pioneer 700-4", "", 4), ("utv4", "Pioneer 700-4")),
    (("utv4", "Talon 4", 2021, "Honda Talon 1000x4", "Talon 1000x4", "", 4), ("utv4", "Talon 4")),
    (("utv4", "RZR XP 4", 2024, "2024 Polaris xp4 1000 sport", "RZR XP 4 1000 Sport", "", 4), ("utv4", "RZR XP 4")),
    (("utv2", "Wolverine X2/RMAX2", 2024, "2024 YAMAHA WOLVERINE X2 1000", "Wolverine X2 1000", "", 2), ("utv2", "Wolverine X2/RMAX2")),
    (("utv2", "Pioneer 1000/700/520 (2-seat)", 2017, "2016 Honda pioneer 1000-3", "Pioneer 1000-3", "", 3), ("utv2", "Pioneer 1000/700/520 (2-seat)")),
    (("atv", "Polaris Sportsman", 2007, "2007 Polaris Sportsman 700", "Sportsman 700", "", None), ("atv", "Polaris Sportsman")),
    (("atv", "Polaris Sportsman", 2015, "2015 Polaris Sportsman 570 4x4", "Sportsman 570", "", None), ("atv", "Polaris Sportsman")),
    (("atv", "Can-Am Renegade", 2019, "2019 Can-Am Renegade X xc 1000", "Renegade X xc 1000", "trade for snowmobile", None), ("atv", "Can-Am Renegade")),
    (("atv", "Kawasaki Brute Force", 2008, "2008 Kawasaki Brute Force 750 ATV with Moose Snow plow", "Brute Force 750", "", None),
     ("atv", "Kawasaki Brute Force")),
    (("atv", "Honda Foreman/Rubicon", 2002, "2002 Honda Foreman Rubicon", "Foreman Rubicon", "", None), ("atv", "Honda Foreman/Rubicon")),
    (("sled", "Polaris RMK/Khaos (mountain)", 2014, "2014 Polaris Pro rmk 800", "Pro RMK 800", "", None), ("sled", "Polaris RMK/Khaos (mountain)")),
    (("sled", "Vintage snowmobile (pre-2000)", 1992, "1992 Polaris Indy Trail", "Indy Trail", "", None), ("sled", "Vintage snowmobile (pre-2000)")),
    (("utv2", "Ranger XP 1000/1500 (2-seat)", 2023, "2023 Polaris Ranger Premium", "Ranger Premium", "", 2), ("utv2", "Ranger XP 1000/1500 (2-seat)")),
    # found in the dry run over the live data: Yamaha's "R MAX 2", a trade wish, and the AI's own wrong model text
    (("utv2", "Wolverine X2/RMAX2", 2021, "2021 Yamaha r max 2  1000xt r", "RMAX2 1000XT R", "", 2), ("utv2", "Wolverine X2/RMAX2")),
    (("utv2", "Wolverine X2/RMAX2", 2022, "2022 Yamaha wolverine r-max", "Wolverine RMAX", "", 2), ("utv2", "Wolverine X2/RMAX2")),
    (("utv2", "Ranger 570/500 (2-seat)", 2007, "07 700 ranger and cash for 4 seat ranger", "Ranger 700", "", 2), ("utv2", "Ranger 570/500 (2-seat)")),
    (("utv2", "Mule (2-seat)", 2022, "2022 Kawasaki mule pro fxr", "Mule Pro-FXT", "", 2), ("utv2", "Mule (2-seat)")),
    (("utv2", "Mule (2-seat)", 2022, "2022 Kawasaki Mule PRO-FXT LE 820 EPS", "Mule PRO-FXT LE 820 EPS", "", 2), ("utv4", "Mule Pro-FXT")),
    (("utv2", "Ranger 570/500 (2-seat)", 2020, "Polaris Crew Cab 570", "Ranger 570", "", 2), ("utv4", "Ranger Crew 570")),
    (("utv2", "Maverick X3 (2-seat)", 2015, "2015 Can Am Maverick", "Maverick 1000R", "", 2), ("utv2", "Maverick (2013-2018, pre-X3, 2-seat)")),
    # 11/21: the seller's title beats the AI's own model text ("Ranger General XP")
    (("utv4", "Ranger Crew 1000", 2022, "2022 Polaris General XP", "Ranger General XP", "", 4), ("utv4", "General 4")),
    (("utv4", "Ranger Crew 1000", 2022, "2022 Polaris General XP4 Deluxe", "Ranger XP4 Deluxe", "", 4), ("utv4", "General 4")),
    (("utv2", "Ranger XP 1000/1500 (2-seat)", 2022, "2022 Polaris General XP1000", "Ranger XP 1000", "", 2), ("utv2", "General 1000 (2-seat)")),
    (("atv", "Polaris Sportsman", 2005, "Kids atv", "Predator 50", "", None), ("atv", "Youth ATV (under 150cc)")),
    (("utv2", "RZR XP 1000/Turbo (2-seat)", 2021, "2021 Polaris  Razor XP100 Highlifter Edition", "RZR XP 1000 High Lifter", "", 2), ("utv2", "RZR XP 1000/Turbo (2-seat)")),
    (("sled", "Polaris RMK/Khaos (mountain)", 2017, "2017 Polaris khoas sks 800 155", "RMK Khaos 800", "", None), ("sled", "Polaris RMK/Khaos (mountain)")),
    (("atv", "Honda Foreman/Rubicon", 1987, "1987 Honda fourtrax foremen 4x4", "Fourtrax Foreman", "", None), ("atv", "Honda Foreman/Rubicon")),
    (("utv4", "Xpedition 5 (XP 5 / ADV 5)", 2024, "2024 Polaris expedition adv 1000 northstar", "Xpedition ADV 5", "", 5), ("utv4", "Xpedition 5 (XP 5 / ADV 5)")),
    # 11/21: the Polaris Xpedition is its own model (two were found 1-2 days late and priced as Rangers)
    (("utv4", "Ranger Crew 1000", 2024, "2024 Polaris Xpedition 1000 ADV with plow", "Xpedition ADV", "", 5), ("utv4", "Xpedition 5 (XP 5 / ADV 5)")),
    (("utv4", "Ranger Crew 1000", 2024, "2024 NEW motor!  Polaris xpedition xp5", "Xpedition XP5", "", 5), ("utv4", "Xpedition 5 (XP 5 / ADV 5)")),
    (("sled", "Ski-Doo Expedition/Skandic/Grand Touring (utility/touring)", 2027, "2027 POLARIS Xpedition XP Northstar", "Xpedition XP", "", None),
     ("utv2", "Xpedition (2-seat)")),
    (("utv2", "Ranger XP 1000/1500 (2-seat)", 2024, "2024 Polaris xpedition xp  northstar ultimate 1000", "Xpedition XP", "", 2), ("utv2", "Xpedition (2-seat)")),
    (("atv", "Polaris Sportsman", 2001, "2001 Polaris Xpedition 425", "Xpedition 425", "", None), ("atv", "Polaris Sportsman")),
    (("atv", "Polaris Sportsman", 2000, "2000 polaris expedition", "Xpedition", "", None), ("atv", "Polaris Sportsman")),
    # 11/16 late finds: a NorthStar filed as a RZR, a General as a Ranger
    (("utv4", "RZR XP 4", 2022, "2022 Polaris xp 1000 northstar ultimate", "XP 1000 Northstar Ultimate", "", 4), ("utv4", "Ranger Crew 1000")),
    (("utv4", "Ranger Crew 1000", 2023, "2023 Polaris General XP 1000 Sport", "General XP 1000 Sport", "", 4), ("utv4", "General 4")),
    (("utv4", "Ranger Crew 1000", 2024, "2024 Polaris ranger crew xp 1000 northstar ult", "Ranger Crew XP 1000", "", 6), ("utv4", "Ranger Crew 1000")),
    (("utv4", "RZR XP 4", 2024, "2024 Polaris RZR XP 4 Ultimate general use", "RZR XP 4", "", 4), ("utv4", "RZR XP 4")),
    (("utv2", None, 2014, "2014 Can-Am Maverick 1000R X xc", "Maverick 1000R", "", 2), ("utv2", "Maverick (2013-2018, pre-X3, 2-seat)")),
    (("utv2", None, 2018, "2018 Can Am Maverick 1000r", "Maverick 1000R", "", 2), ("utv2", "Maverick (2013-2018, pre-X3, 2-seat)")),
    (("utv2", None, 2019, "2019 Can Am Maverick Sport 1000", "Maverick Sport", "", 2), ("utv2", None)),
    (("utv2", None, 2018, "2018 Can Am Maverick", "Maverick", "", 2), ("utv2", None)),           # 2017-18: X3 or not, can't tell
]


def test_resolve_against_the_audit():
    from app.categories import resolve, FAMILY_CATEGORY
    wrong = [(args[3], got, want) for args, want in RESOLVE_CASES if (got := resolve(*args)) != want]
    assert not wrong, wrong
    assert all(f is None or FAMILY_CATEGORY[f] == c for _, (c, f) in RESOLVE_CASES)


def test_placeholder_and_auction_prices_are_not_deals():
    from app import score
    row = {"id": "x", "category": "utv4", "family": "Ranger Crew 1000", "year": 2021, "price": 12345, "is_new": 0, "strike_price": None,
           "first_price": None, "motivated": 0, "is_dealer": 0, "seller_type": None, "red_flags": "[]", "miles": None, "hours": None,
           "title": "2021 Polaris ranger 1000xp", "description": ""}
    s, pct, why = score.score(row, 19524, 40, True)
    assert s == 35 and pct is None and "placeholder" in why[0], (s, why)
    s, pct, why = score.score(dict(row, price=9000, title="2021 Polaris ranger 1000xp November Auction"), 19524, 40, True)
    assert s == 35 and "auction" in why[0], (s, why)
    s, _, why = score.score(dict(row, price=9000, description="Online auction ends Thursday at 7pm, bid now"), 19524, 40, True)
    assert s == 35, why
    s, _, _ = score.score(dict(row, price=9000, description="I bought it at an auction two years ago, runs great"), 19524, 40, True)
    assert s > 60


def test_fast_lane_covers_the_buy_box_and_searches_reach_it():
    """11/16: a quarter of 4-seat buy-box listings were found 15+ hours after posting - the box reaches 150 mi but
    searches covered 100, and the fast lane ran 3 of the 16 box searches."""
    from app.categories import CATEGORIES
    st = {"radius_mi": "100", "alert_rules": json.dumps({"utv4": {"enabled": True, "within_mi": "150"},
                                                         "atv": {"enabled": False, "within_mi": "200"}, "trailer": {"enabled": True}})}
    assert db.search_radius(st, "utv4") == 150 and db.search_radius(st, "atv") == 100 and db.search_radius(st, "trailer") == 100
    assert db.search_radius({"radius_mi": "100", "alert_rules": json.dumps({"utv4": {"enabled": True, "within_mi": "900"}})}, "utv4") == 300
    con = reset([])
    quick = {r["query"] for r in con.execute("SELECT query FROM searches WHERE quick = 1")}
    assert quick == set(CATEGORIES["utv4"]["quick"]) | set(CATEGORIES["trailer"]["quick"]) | set(CATEGORIES["mower"].get("quick", [])), quick
    assert {"ranger northstar", "can am defender max", "tandem axle trailer"} <= quick and "kawasaki teryx4" not in quick
    assert "car hauler trailer" not in quick                 # 11/27: trailer fast lane trimmed to 4 (still runs hourly)
    assert scan.QUICK_SEARCHES_PER_RUN < len(quick)          # a slice per run, longest-waiting first


def test_review_1121_budget_removals_and_ring():
    from unittest.mock import AsyncMock, patch
    from app.categories import CATEGORIES
    t = db.now()
    # --- each lane has its own share of the hourly page budget; one lane's loads don't use up another's
    con = reset([])
    quick, full = scan.FBBudget(con, lane="quick"), scan.FBBudget(con, lane="all")
    for _ in range(scan.LANE_ALLOWANCE["quick"]):
        quick.record()
    assert quick.left() == 0 and full.left() == scan.LANE_ALLOWANCE["all"], (quick.left(), full.left())
    assert sum(scan.LANE_ALLOWANCE[k] for k in ("quick", "all", "sweep")) <= scan.FB_HOURLY_BUDGET
    for _ in range(scan.FB_HOURLY_BUDGET):        # ...but the cap across all lanes still holds
        full.record()
    assert scan.FBBudget(con, lane="sweep").left() <= 0
    # --- a pending listing that was then deleted is taken as removed after two unreadable pages (it used to stay
    #     "Pending" forever and be re-tried every scan); a page that reads again clears the count and is counted
    con = reset([{"id": "facebook:p", "ext_id": "p", "status": "pending", "detail_fetched": 1},
                 {"id": "facebook:a", "ext_id": "a", "status": "active", "detail_fetched": 1},
                 {"id": "facebook:back", "ext_id": "back", "status": "active", "detail_fetched": 1, "detail_misses": 1},
                 {"id": "facebook:zombie", "ext_id": "zombie", "status": "pending", "detail_fetched": 1, "detail_misses": 532}])
    assert con.execute("SELECT status FROM listings WHERE id = 'facebook:zombie'").fetchone()[0] == "pending"
    db.init()                                                                  # the one-off clean-up of stuck ones
    assert db.connect().execute("SELECT status FROM listings WHERE id = 'facebook:zombie'").fetchone()[0] == "gone"
    for lid in ("facebook:p", "facebook:a"):
        scan.record_miss(con, lid)
        assert con.execute("SELECT status FROM listings WHERE id = ?", (lid,)).fetchone()[0] in ("pending", "active")
        scan.record_miss(con, lid)
        assert con.execute("SELECT status FROM listings WHERE id = ?", (lid,)).fetchone()[0] == "gone", lid
    scan.apply_detail(con, "facebook:back", {"status": "active", "price": 10000}, 10000); con.commit()
    got = {r["key"]: r["value"] for r in con.execute("SELECT key, value FROM settings WHERE key LIKE 'miss_%'")}
    assert got == {"miss_confirmed": "2", "miss_recovered": "1"}, got
    assert con.execute("SELECT detail_misses FROM listings WHERE id = 'facebook:back'").fetchone()[0] == 0
    # --- ring cities: each instant-alert category's broad searches, from every ring city, longest-waiting first
    con = reset([])
    con.execute("UPDATE settings SET value = ? WHERE key = 'alert_rules'", (json.dumps({"utv4": {"enabled": True}, "trailer": {"enabled": False}}),))
    con.execute("INSERT OR REPLACE INTO settings(key, value) VALUES ('fb_ring', 'duluth, mankato')"); con.commit()
    due = scan.ring_due(con, db.settings(con))
    assert len(due) == 2 * len(CATEGORIES["utv4"]["ring"]) and {d[2] for d in due} == {"utv4"}, due
    con.execute("INSERT INTO ring_runs VALUES ('duluth', 'ranger crew', ?)", (t,))                       # just ran
    con.execute("INSERT INTO ring_runs VALUES ('mankato', 'ranger crew', ?)", (t - 4 * 3600,)); con.commit()   # due again
    due = scan.ring_due(con, db.settings(con))
    assert ("duluth", "ranger crew", "utv4") not in due and due[-1] == ("mankato", "ranger crew", "utv4"), due
    assert "polaris xpedition" in {r[0] for r in con.execute("SELECT query FROM searches WHERE quick = 1")}


def test_silent_four_seater_is_priced_as_the_two_seat_model():
    """11/21: a "2022 Polaris General XP" at $13,000 scored 90 in the 4-seat box; the ad never says 4 seats and
    $13,000 is the 2-seat General's price. Without the seller saying so, the cheaper model is the yardstick."""
    from app import score
    from app.categories import seats_stated
    assert seats_stated("2022 Polaris General XP 4 1000", "") and seats_stated("2022 General XP", "great 4 seater for the family")
    assert seats_stated("2021 Can-Am Defender MAX", None) and seats_stated("2020 Ranger crew", None)
    assert not seats_stated("2022 Polaris General XP", "Runs good, no issues. Around 2000 miles.")
    assert not seats_stated("2022 Polaris General XP 4x4", "looking to trade for a 4 seater")
    # the 11/21 hand audit: every way a real 4-seater's ad said so that the first pattern missed ...
    for title in ("2027 CFMOTO ZFORCE Z10-4", "2026 CFmoto u10 pro xl highland", "2015 can am maverick maxx xrs dps",
                  "2021 CAN AM MAVERICK DS TURBO R MAX", "2022 Can Am Maverick X3 Turbo Maxx1000", "2025 Kawasaki Mule Pro-DXT Diesel",
                  "2026 Venom EV Stealth 4 - Seater Non-Lifted", "2026 HONDA SXS10M5DT used", "2026 Honda Pioneer 1000-5D Deluxe",
                  "2022 Honda Pioneer 5 1000", "2016 Honda Pioneer 1005", "Honda Pioneer Deluxe5", "2019 honda pioneer 7004s",
                  "2013 Polaris rzr 800 4 s", "2025 Polaris pro 4 s sport", "2022 Polaris Pro R4 Launch Edition", "2022 Polaris RZR Pro 4",
                  "2025 Polairs rzr pro s 4", "2024 Polaris turbo 4r premium", "2022 Polaris RZR 4xp 1000", "2018 Polaris 1000xp4",
                  "2019 Polaris  Xp41000", "2018 RZR  XPT4 ESP dynamics", "2021 Polaris rzr xp turbo 4", "2016 Polaris  RZRXP4 turbo",
                  "2020 Polaris  Rzr cp 4 1000", "2023 Polaris RangerCrew XP1000 Northstar Ult.", "2024 Yamaha wolverine 4max",
                  "2024 Kawasaki krx4es", "Kawasaki Teryx 4S 800", "2026 POLARIS XPEDITION 5 NORTHSTAR", "2024 Polaris Razor 4 XP1000 Sport",
                  "2026 CFMOTO ZForce 950 Sport-4 Lifetime Engine Warranty", "2026 CF MOTO       Z FORCE 950 SPORT - 4"):
        assert seats_stated(title, ""), title
    for said in ("Seats 6 or 4 comfortably!", "with seating for six.", "4 bucket seats. Front brush guard", "Can seat up to 4",
                 "NO TRADES 4 seater side by side.", "Seats 6 passengers 3 year warranty", "Diesel Cushman with back row seating.",
                 "5 passanger utv with many extras", "Have the rear seats also", "For sale ranger crew 1000",
                 "looking to get into a 2 seater as i don't need a 4 seater"):
        assert seats_stated("2020 Polaris utv", said), said
    # ... and the 2- and 3-seat models that must stay "not stated"
    for title in ("2022 Polaris General 1000 XP", "2023 Polaris General XP 1000 Premium EX-L", "2026 Can Am commander xt 1000r",
                  "2014 Can Am Commander 1000 Limited 4x4", "2026 CAN-AM defender  6x6 limited cab hd10", "2021 CAN-AM Maverick X3 DS Turbo R",
                  "2024 Kawasaki Mule Pro-Fx 1000 HD Edition", "Kawasaki Teryx 4x4", "2016 Honda Pioneer 1000", "2014 Polaris rzr",
                  "2021 Polaris northstar xp 1000", "2024 Polaris Xpedition XP NorthStar", "2022 Yamaha Wolverine rmax 1000 limited edition",
                  "2022 Polaris Ranger 1000 4 new tires", "2019 Polaris RZR XP 1000 4 point harnesses",
                  "2022 Maverick Sport 1000r 4 new tires", "2023 Can-Am Maverick Sport 4x4"):
        assert not seats_stated(title, ""), title
    for said in ("Selling because we bought a 4 seater", "upgrading to a crew", "cash for 4 seat ranger", "need a 6 seater for the family now",
                 "Third seat in front row. 5k miles.", "heated seats, 4500 lb winch", "Wet sounds 4 speaker sound bar"):
        assert not seats_stated("2020 Polaris utv", said), said
    con = reset([])
    t = db.now()
    _insert(con, [dict(category="utv4", family="General 4", year=2022, price=19000 + 50 * i, title=f"general xp 4 {i}", listed_at=t - 3600) for i in range(9)]
            + [dict(category="utv2", family="General 1000 (2-seat)", year=2022, price=14000 + 50 * i, title=f"general xp 1000 {i}", listed_at=t - 3600) for i in range(9)]
            + [dict(id="facebook:silent", ext_id="silent", category="utv4", family="General 4", year=2022, price=13000,
                    title="2022 Polaris General XP", description="Runs good, no issues.", listed_at=t - 3600),
               dict(id="facebook:said", ext_id="said", category="utv4", family="General 4", year=2022, price=13000,
                    title="2022 Polaris General XP 4", description="Runs good, no issues.", listed_at=t - 3600)])
    score.rescore_all(con)
    got = {r["id"]: r for r in con.execute("SELECT id, expected, score, reasons, usage_note, family, category FROM listings")}
    silent, said = got["facebook:silent"], got["facebook:said"]
    assert said["expected"] > 18500 and said["score"] >= 85, dict(said)
    assert silent["expected"] < 15000 and silent["score"] < 65 and "priced as the 2-seat model" in silent["reasons"], dict(silent)
    assert "2-seat model (General 1000 (2-seat))" in silent["usage_note"] and (silent["family"], silent["category"]) == ("General 4", "utv4")
    comps = score._comps(con)
    assert "facebook:silent" in {c.id for c in comps["General 1000 (2-seat)"]} and "facebook:silent" not in {c.id for c in comps["General 4"]}
    assert "facebook:said" in {c.id for c in comps["General 4"]}


def test_parse_pwc_and_sled_fields():
    from app import parse as P
    class R:
        def __init__(self, body): self._b = body
        def raise_for_status(self): pass
        def json(self): return {"response": self._b}
    class H:
        def __init__(self, body): self.body = body
        async def post(self, *a, **k): return R(self.body)
    row = {"source": "facebook", "title": "t", "price": 1, "location": None, "seller_type": None, "description": ""}
    sled = asyncio.run(P.parse(H(json.dumps({"category": "sled", "relevant": True, "family": "Ski-Doo Summit/Freeride (mountain)",
                                              "track_in": "154", "cc": 850, "units": 1})), row))
    assert sled["category"] == "sled" and sled["track_in"] == 154 and sled["cc"] == 850 and sled["units"] == 1, sled
    pwc = asyncio.run(P.parse(H(json.dumps({"category": "pwc", "relevant": True, "family": "Yamaha VX",
                                             "units": 2, "track_in": 137})), row))
    assert pwc["units"] == 2 and pwc["track_in"] is None, pwc


def test_scorecard_buckets_and_snapshot():
    from app import score
    t = db.now()
    # caught an hour after posting; ATVs, which are judged over 3 days (UTVs get 14 - see the 11/14 review test)
    old = {"first_seen": t - 5 * 86400 + 3600, "listed_at": t - 5 * 86400, "category": "atv"}
    rows = []
    for i in range(30):   # great: 15 of 30 sold within 3 days; overpriced: 3 of 30
        rows.append(dict(old, id=f"facebook:g{i}", ext_id=f"g{i}", score=80, status="sold" if i < 15 else "active",
                         ended_at=t - 4 * 86400 if i < 15 else None))
        rows.append(dict(old, id=f"facebook:o{i}", ext_id=f"o{i}", score=30, status="sold" if i < 3 else "active",
                         ended_at=t - 4 * 86400 if i < 3 else None))
    rows.append(dict(old, id="facebook:dealer", ext_id="dealer", score=90, is_dealer=1, status="sold", ended_at=t))
    rows.append({"id": "facebook:fresh", "ext_id": "fresh", "score": 90, "status": "sold", "ended_at": t, "category": "atv"})   # posted < 3 days ago
    rows.append(dict(old, id="facebook:backlog", ext_id="backlog", score=90, status="sold", seen_active=0, ended_at=t))
    rows.append(dict(old, id="facebook:old", ext_id="old", score=90, status="sold", ended_at=t,                 # found weeks late
                     listed_at=t - 30 * 86400))
    rows.append(dict(old, id="facebook:scam", ext_id="scam", score=30, status="gone", ended_at=t - 4 * 86400))  # removal: not a sale
    rows.append(dict(old, id="facebook:slow", ext_id="slow", score=30, status="sold", ended_at=t))             # sold, but after day 3
    con = reset(rows)
    s = score.scorecard(con)
    top, bottom = s["buckets"][0], s["buckets"][-1]
    assert (top["n"], top["ended"], top["pct"], top["days"]) == (30, 15, 50.0, 1.0), top
    assert (bottom["n"], bottom["ended"], bottom["pct"]) == (32, 3, 9.4), bottom
    assert s["verdict"].startswith("Working") and "5.3x" in s["verdict"], s["verdict"]
    score.snapshot_scorecard(con); score.snapshot_scorecard(con)          # same day: one row
    assert con.execute("SELECT COUNT(*) FROM scorecard_log").fetchone()[0] == 1
    api = client().get("/api/scorecard").json()
    assert api["history"][0]["buckets"][0]["pct"] == 50.0 and api["listings"] == 62, api["history"]


def test_usage_doubt():
    from app import usage
    u = lambda desc, **k: usage.doubt(dict({"title": "t", "description": desc, "category": "utv4", "year": 2022,
                                            "is_new": 0, "miles": None, "hours": None}, **k))
    assert "since a repair" in u("brand new primary and secondary clutch replaced 60 miles ago", miles=60)
    assert "since a repair" in u("6500 miles on rebuilt motor. $7500 obo", miles=6500, year=2016)
    assert "since a repair" in u("800 miles on new top end", miles=800, category="sled", year=1998)
    assert u("pristine condition with only 36 hours on the engine", hours=36, category="pwc", year=2024) is None
    assert u("has 4,200 miles, clutch replaced 60 miles ago", miles=4200) is None          # total is stated
    assert u("only 60 miles, basically new", miles=60) is None                              # clearly stated
    assert "unusually low" in u("great machine", miles=60)                                  # 2022 with 60 mi, unexplained
    assert u("great machine", miles=60, year=2026) is None and u("nice", miles=3000) is None
    assert "60 miles since a repair" in u("clutch replaced 60 miles ago")                   # nothing recorded, still flagged
    assert u("runs great") is None and u("clutch replaced 60 miles ago", category="mower") is None


def test_doubtful_mileage_does_not_move_the_price():
    from app import score
    con = reset([])
    _family(con)
    t = db.now()
    for lid, desc in (("facebook:doubt", "clutch replaced 60 miles ago"), ("facebook:real", "only 60 miles on it")):
        con.execute("""INSERT INTO listings(id, source, ext_id, url, title, description, price, first_seen, last_seen, status,
                         parsed, relevant, category, family, year, miles, is_new, red_flags, reasons)
                       VALUES (?, 'facebook', ?, 'u', 't', ?, 15000, ?, ?, 'active', 1, 1, 'utv4', 'RZR XP 4', 2022, 60,
                               0, '[]', '[]')""", (lid, lid, desc, t, t))
    con.commit()
    score.rescore_all(con)
    d = con.execute("SELECT * FROM listings WHERE id = 'facebook:doubt'").fetchone()
    r = con.execute("SELECT * FROM listings WHERE id = 'facebook:real'").fetchone()
    assert d["usage_doubt"] and "for use" not in (d["usage_note"] or ""), dict(d)
    assert "Ask for the actual miles" in d["offer_notes"], d["offer_notes"]
    assert r["usage_doubt"] is None and "for use" in r["usage_note"] and r["expected"] > d["expected"], (r["expected"], d["expected"])


def test_distance_prefers_the_map_pin():
    from app import geo
    assert craigslist.coords('<div id="map" data-latitude="45.035486" data-longitude="-93.781070" data-accuracy="20">') == (45.035486, -93.78107)
    assert craigslist.coords('<div data-latitude="0" data-longitude="0">') == (None, None) and craigslist.coords("x") == (None, None)
    home, cache = (45.04, -93.49), {"Anoka, MN": (45.1977, -93.3872), "JUNK DEALER, MN": (None, None)}
    assert 10 < geo.distance({"lat": None, "lon": None, "location": "Anoka"}, home, cache) < 14
    assert 12 < geo.distance({"lat": 45.035486, "lon": -93.78107, "location": "JUNK DEALER"}, home, cache) < 16
    assert geo.distance({"lat": None, "lon": None, "location": "JUNK DEALER"}, home, cache) is None
    con = reset([{"location": None, "lat": 45.035486, "lon": -93.78107}])
    assert 12 < client().get("/api/listings").json()[0]["distance"] < 16


def _trailer(con, lid, price, **k):
    t = db.now()
    row = dict(id=lid, source="facebook", ext_id=lid, url="u", title=lid, price=price, first_seen=t, last_seen=t,
               status="active", parsed=1, relevant=1, category="trailer", family="Equipment / deckover", len_ft=20,
               width_ft=6.83, axles=2, gvwr_lb=10000, is_new=0, red_flags="[]", reasons="[]", year=2026)
    row.update(k)
    con.execute(f"INSERT INTO listings({','.join(row)}) VALUES ({','.join('?' * len(row))})", list(row.values()))


def test_trailer_new_price_ceiling_and_weight_class():
    from app import score
    con = reset([])
    for i, p in enumerate((9500, 9800, 10200, 9900, 10500, 9700)):          # 14K wide-bodies: a different trailer
        _trailer(con, f"big{i}", p, gvwr_lb=14000, width_ft=8.5, len_ft=20 + i % 2)
    for i in range(4):                                                       # new 10K deckovers at a dealer
        _trailer(con, f"new{i}", 7099, is_new=1, is_dealer=1, width_ft=8.5)
    _trailer(con, "newheavy", 9995, is_new=1, is_dealer=1, width_ft=8.5, gvwr_lb=None)   # unlabeled: ignored for the ceiling
    _trailer(con, "new10k", 8900, is_new=1, is_dealer=1, width_ft=8.5)                  # pricier 10K: low end still wins
    _trailer(con, "mine", 5500, miles=500, listed_at=db.now() - 4 * 86400)
    _trailer(con, "newmoney", 6800, listed_at=db.now() - 4 * 86400)
    con.commit()
    score.rescore_all(con)
    r = con.execute("SELECT * FROM listings WHERE id = 'mine'").fetchone()
    assert r["new_price"] == 7099 and r["expected"] == int(7099 * 0.85), dict(r)        # not the 14K per-foot price
    assert r["score"] < 65 and "low use" not in r["reasons"], (r["score"], r["reasons"])  # no odometer bonus on a trailer
    assert "New ones like this list around $7,099" in r["offer_notes"], r["offer_notes"]
    n = con.execute("SELECT * FROM listings WHERE id = 'newmoney'").fetchone()
    assert n["score"] <= 50 and "price of a new one" in n["reasons"], (n["score"], n["reasons"])
    assert score.gvwr_class(7000) == 1 and score.gvwr_class(9990) == 2 and score.gvwr_class(14000) == 3
    # a cheaper new trailer of the same size and class filed under another open-deck type still sets the ceiling
    _trailer(con, "newutil1", 4795, is_new=1, is_dealer=1, family="Open utility (rails / mesh sides)", len_ft=18)
    _trailer(con, "newutil2", 4995, is_new=1, is_dealer=1, family="Tilt / car hauler flatbed", len_ft=18)
    con.commit()
    score.rescore_all(con)
    r = con.execute("SELECT * FROM listings WHERE id = 'mine'").fetchone()
    assert r["new_price"] in (4795, 4995) and r["score"] <= 50 and "price of a new one" in r["reasons"], dict(r)


def test_facebook_backoff_ladder():
    con = reset([])
    st = db.settings(con)
    # 11/27: one empty run is a short look-again (15 min, no Telegram); only a repeat is a pause of hours
    msg = scan.fb_backoff(con, st, walled=True, fb_found=0)
    st = db.settings(con)
    assert msg.startswith(scan.SHORT_PAUSE) and "15 min" in msg and st["fb_backoff_level:home"] == "1", msg
    assert 600 < int(st["fb_backoff_until:home"]) - db.now() <= 900
    msg = scan.fb_backoff(con, st, walled=True, fb_found=0); st = db.settings(con)
    assert msg.startswith("pausing Facebook via home IP for 2 h") and st["fb_backoff_level:home"] == "2", msg
    assert int(st["fb_backoff_until:home"]) - db.now() > 7000
    scan.fb_backoff(con, st, walled=True, fb_found=0); st = db.settings(con)
    assert st["fb_backoff_level:home"] == "3" and int(st["fb_backoff_until:home"]) - db.now() > 14000     # 4 h
    scan.fb_backoff(con, st, walled=False, fb_found=12); st = db.settings(con)
    assert st["fb_backoff_level:home"] == "0"                                                             # good run resets
    assert scan.fb_backoff(con, st, walled=False, fb_found=0) is None


def test_facebook_routes_and_proxy():
    from app.sources.facebook import proxy_config
    from app import web
    assert proxy_config("http://jon:s3cret@proxy.torguard.org:6060") == {"server": "http://proxy.torguard.org:6060", "username": "jon", "password": "s3cret"}
    assert proxy_config("") is None and proxy_config("socks5://h:1080") == {"server": "socks5://h:1080"}
    try:
        proxy_config("ftp://x"); assert False
    except ValueError:
        pass
    assert web._mask_proxy("http://jon:s3cret@h:1") == "http://jon:********@h:1" and web._mask_proxy("http://h:1") == "http://h:1"
    now = db.now()
    assert scan.fb_routes({"fb_route": "auto", "fb_proxy": ""}) == ["home"]
    assert scan.fb_routes({"fb_route": "auto", "fb_proxy": "http://u:p@h:1"}) == ["home", "proxy"]
    assert scan.fb_routes({"fb_route": "proxy", "fb_proxy": ""}) == ["home"]              # nothing configured: fall back
    st = {"fb_route": "auto", "fb_proxy": "http://u:p@h:1", "fb_backoff_until:home": str(now + 3600)}
    assert scan.fb_pick_route(st, now) == ("proxy", 0)                                     # home blocked -> proxy
    st["fb_backoff_until:proxy"] = str(now + 7200)
    assert scan.fb_pick_route(st, now) == (None, now + 3600)                               # both blocked -> wait for soonest
    con = reset([])
    c = client()
    assert c.put("/api/settings", json={"fb_proxy": "nonsense"}).status_code == 400
    assert c.put("/api/settings", json={"fb_proxy": "http://jon:s3cret@h:1", "fb_route": "auto"}).status_code == 200
    assert c.get("/api/settings").json()["settings"]["fb_proxy"] == "http://jon:********@h:1"
    c.put("/api/settings", json={"fb_proxy": "http://jon:********@h:1"})                 # masked value echoed back: unchanged
    assert db.settings(db.connect())["fb_proxy"] == "http://jon:s3cret@h:1"
    msg = scan.fb_backoff(con, db.settings(db.connect()), walled=True, fb_found=0, route="home")
    assert "via home IP" in msg and "switching to the VPN proxy" in msg, msg


def test_deal_alerts_need_enough_savings():
    old = {"listed_at": db.now() - 3 * 3600}       # past the just-listed window, so only the deal path can send
    con = reset([dict(old, score=85, price=2800, expected=3400),                          # 18% / $600 under: not worth a flip
                 dict(old, id="facebook:1", ext_id="1", title="big", score=85, price=12000, expected=16500),  # 27% / $4,500
                 dict(old, id="facebook:2", ext_id="2", title="sold", score=85, price=12000, expected=16500,
                      expected_sold=13000)],                                                # sells for 13k: only $1,000 real savings
                alert_min_pct="20", alert_min_usd="1500")
    asyncio.run(alerts(con))
    assert SENT == ["facebook:1"], SENT
    con = reset([dict(old, score=85, price=2800, expected=3400)])                           # floors off: the old behaviour
    asyncio.run(alerts(con))
    assert SENT == ["facebook:0"], SENT


def test_alert_bar_per_category():
    import json as _j
    old = {"listed_at": db.now() - 3 * 3600}
    rules = {"utv4": {"enabled": True, "min_score": "75"}, "mower": {"enabled": True}}
    con = reset([dict(old, score=77, price=12000, expected=16500),                                   # UTV at 77: its bar is 75
                 dict(old, id="facebook:1", ext_id="1", title="mower", category="mower", family="Toro TimeCutter",
                      score=77, price=1000, expected=3000)],                                         # mower at 77: global 80
                alert_threshold="80", alert_rules=_j.dumps(rules))
    asyncio.run(alerts(con))
    assert SENT == ["facebook:0"], SENT
    # $ floor per category: $700 saved clears a mower's $500, not the global $1,500
    rules = {"utv4": {"enabled": True}, "mower": {"enabled": True, "min_usd": "500"}}
    con = reset([dict(old, id="facebook:m", ext_id="m", title="mower", category="mower", family="Toro TimeCutter",
                      score=85, price=2300, expected=3000),
                 dict(old, id="facebook:u", ext_id="u", title="utv", score=85, price=4000, expected=5200)],  # 23% but $1,200
                alert_threshold="80", alert_min_pct="20", alert_min_usd="1500", alert_rules=_j.dumps(rules))
    asyncio.run(alerts(con))
    assert SENT == ["facebook:m"], SENT
    resp = client().put("/api/settings", json={"alert_rules": {"utv4": {"enabled": True, "min_score": "74.0"}}})
    assert resp.status_code == 200 and resp.json()["alert_rules"]["utv4"]["min_score"] == "74", resp.text


def test_listings_carry_map_points():
    con = reset([{"lat": 45.1, "lon": -93.4, "location": "Anoka, MN"},
                 {"id": "facebook:1", "ext_id": "1", "location": "Anoka, MN"},
                 {"id": "facebook:2", "ext_id": "2", "location": "Nowhere, MN"}])
    con.execute("INSERT OR REPLACE INTO geocache VALUES ('Anoka, MN', 45.1977, -93.3872)"); con.commit()
    resp = client().get("/api/listings")
    rows = {d["id"]: d for d in resp.json()}
    assert (rows["facebook:0"]["lat"], rows["facebook:0"]["approx"]) == (45.1, False)       # own pin
    assert (rows["facebook:1"]["lat"], rows["facebook:1"]["approx"]) == (45.1977, True)     # town
    assert rows["facebook:2"].get("lat") is None                 # no point: field left out (the page reads missing as null)
    assert resp.headers["X-Home"].startswith("45.")


def test_facebook_lock_is_exclusive():
    async def go():
        a = await scan.acquire_fb_lock(1)
        b = await scan.acquire_fb_lock(1)      # held by a -> None after the wait
        a.close()
        c = await scan.acquire_fb_lock(1)
        return a is not None, b, c is not None
    assert asyncio.run(go()) == (True, None, True)


def test_thin_same_year_comps_follow_the_year_trend():
    """Jon 2026-10-04: a 2022 Maverick X3 MAX got a lower typical than a 2020 because its 7 near comps were
    mostly cheap 2023s, while the 2020 (only 3 near comps) was priced off the family's year trend."""
    from app import score
    comps = [(2020, 25000), (2021, 17000), (2021, 22499), (2022, 25500), (2023, 18700), (2023, 18995),
             (2023, 21000), (2023, 24900), (2024, 25000), (2024, 31000), (2025, 29000), (2025, 33000), (2019, 16500)]
    con = reset([{"id": f"facebook:m{i}", "ext_id": f"m{i}", "family": "Maverick X3 MAX", "year": y, "price": p}
                 for i, (y, p) in enumerate(comps)])
    c = score._comps(con)
    row = {"id": "x", "family": "Maverick X3 MAX", "category": "utv4", "deck_in": None, "miles": None, "hours": None,
           "equipment": "[]"}
    t2020 = score.expected_price(dict(row, year=2020), c)
    t2022 = score.expected_price(dict(row, year=2022), c)
    assert t2022[0] >= t2020[0], (t2020, t2022)
    assert "price-by-year trend" in (t2022[3] or ""), t2022
    # vintage / trailer / "Other" families never lean on a trend
    con.execute("UPDATE listings SET family = 'Other 4-seat UTV'"); con.commit()
    other = score.expected_price(dict(row, family="Other 4-seat UTV", year=2022), score._comps(con))
    assert "trend" not in (other[3] or ""), other


def test_trim_levels():
    from app.equipment import trim_level
    t = lambda fam, title, desc="", trim=None: trim_level({"family": fam, "title": title, "description": desc, "trim": trim})
    assert t("Maverick X3 MAX", "2021 Can-Am Maverick X3 MAX X RS Turbo RR") == "top_trim"
    assert t("Maverick X3 MAX", "2022 Maverick X3 Max", "DS for sale, 2100 miles") == "base_trim"
    assert t("Maverick X3 (2-seat)", "2023 Maverick X3 DS Turbo RR") is None          # RR: the middle
    assert t("Maverick X3 MAX", "2022 Maverick X3 Max", "x" * 400 + " upgraded to x ds wheels") is None   # too deep
    assert t("RZR Pro XP 4", "Polaris RZR Pro XP 4", "Valley Power and Sport, Rochester") is None
    assert t("RZR Pro XP 4", "2024 Polaris RZR Pro XP 4 Sport") == "base_trim"
    assert t("RZR Pro XP 4", "2024 Polaris pro xp 4", trim="Sport") == "base_trim"
    assert t("Commander MAX", "2022 Commander MAX XT-P 1000R") == "top_trim"
    assert t("Commander MAX", "2024 Commander MAX XT 1000R") is None                  # XT prices like the middle
    assert t("Ranger Crew 1000", "Ranger Crew NorthStar Ultimate") is None            # cab editions = equipment


def test_trim_moves_typical():
    from app import score
    con = reset([])
    _family(con)
    con.execute("UPDATE listings SET equipment = '[]'"); con.commit()
    comps = score._comps(con)
    eff = {"utv4": {"cab": 0.08, "heat": 0.05, "ac": 0.03, "plow": 600, "trailer": 1500, "base_trim": -0.08, "top_trim": 0.06}}
    row = {"id": "x", "family": "RZR XP 4", "year": 2022, "category": "utv4", "deck_in": None, "miles": None, "hours": None}
    mid = score.expected_price(dict(row, equipment="[]"), comps, eff)
    low = score.expected_price(dict(row, equipment='["base_trim"]'), comps, eff)
    top = score.expected_price(dict(row, equipment='["top_trim"]'), comps, eff)
    assert low[0] < mid[0] < top[0], (low, mid, top)
    assert "lower trim" in low[3] and "top trim" in top[3], (low[3], top[3])


def test_price_band_search_url_and_splits():
    from app import sweep
    from app.sources.facebook import search_url
    u = search_url("plymouth-mn", "jet ski", 100, price=(2000, 3499))
    assert "&minPrice=2000&maxPrice=3499" in u and "minPrice" not in search_url("plymouth-mn", "jet ski", 100)
    bands = sweep.default_bands("pwc")
    assert bands[0] == (500, 1999) and bands[-1][1] == 29999
    assert all(bands[i][1] + 1 == bands[i + 1][0] for i in range(len(bands) - 1))          # no gaps, no overlap
    assert sweep.split(2000, 3499) == ((2000, 2750), (2751, 3499))
    assert sweep.split(2000, 2150) is None                                                 # too narrow to split


def test_sweep_finds_old_listings_quietly_and_splits_full_bands():
    from app import sweep
    con = reset([], active_hours="0-24")
    con.execute("DELETE FROM sweep_queue")
    con.execute("UPDATE searches SET enabled = 0 WHERE query != 'jet ski'")
    con.commit()
    now = db.now()
    calls = []

    def item(i, price, age_h):
        return {"ext_id": str(i), "url": "u", "title": f"ski {i}", "price": price, "location": "Hudson, WI",
                "listed_at": now - age_h * 3600, "status": "active"}

    class FakeFB:
        wall = False

        def __init__(self, pw, proxy=None, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            pass

        async def search(self, q, loc, radius, sort="newest", scrolls=None, sold=False, price=None):
            calls.append((q, price))
            if FakeFB.wall or price is None:
                return [] if FakeFB.wall else [item(999, 1, 1)]
            if price in ((500, 1999), (500, 1250)):        # a full page of listings 40 days old
                return [item(100 + i, 900, 24 * 40) for i in range(15)]
            if price == (2000, 3499):
                return [item(1, 3000, 24 * 40), item(2, 2500, 2)]   # one 40 days old, one posted 2 h ago
            return []

    class FakePW:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            pass

    async def no_pause():
        pass

    sweep.Facebook, sweep.async_playwright, sweep.pause = FakeFB, lambda: FakePW(), no_pause
    asyncio.run(sweep.run())
    st = sweep.status(con)
    ran = sweep.DAY_SEARCHES                                                   # one of them was full and split in two
    assert st["round"] == 1 and st["searches"] == 8 + 2 and st["todo"] == st["searches"] - ran, st
    assert calls[:2] == [("jet ski", (500, 1999)), ("jet ski", (2000, 3499))], calls
    rows = {r["ext_id"]: r["backlog"] for r in con.execute("SELECT ext_id, backlog FROM listings")}
    assert rows["1"] == 1 and rows["2"] == 0 and rows["100"] == 1, rows      # old = backlog; 2 h old = a normal find
    halves = [(r["lo"], r["hi"]) for r in con.execute("SELECT lo, hi FROM sweep_queue WHERE lo < 2000 AND state = 'todo'")]
    assert halves == [(500, 1250), (1251, 1999)], halves

    # an old find scoring like a great deal is not sent (11/14: instant alerts are for fresh listings and fresh
    # price cuts); when its seller cuts the price it alerts after all
    con.execute("""UPDATE listings SET parsed = 1, relevant = 1, category = 'pwc', score = 90, is_dealer = 0,
                     red_flags = '[]', reasons = '[]' WHERE ext_id IN ('1', '2')""")
    con.commit()
    asyncio.run(alerts(con))
    assert SENT == ["facebook:2"], SENT
    assert con.execute("SELECT alerted_score FROM listings WHERE ext_id = '1'").fetchone()[0] is None
    scan.set_price(con, "facebook:1", 3000, 2700)                                     # a 10% price cut: alerts after all
    con.execute("UPDATE listings SET score = 100 WHERE ext_id = '1'")
    con.commit()
    SENT.clear()
    asyncio.run(alerts(con))
    assert SENT == ["facebook:1"], SENT

    # Facebook answering with nothing: the bands go back on the list and Facebook is paused
    before = sweep.status(con)["todo"]
    FakeFB.wall = True
    asyncio.run(sweep.run())
    assert sweep.status(con)["todo"] == before
    st = db.settings(con)
    # 11/27: the first empty run is a 15-minute look-again and no Telegram ...
    assert 0 < int(st["fb_backoff_until:home"]) - db.now() <= 900 and st["fb_backoff_level:home"] == "1", st
    assert "last_problem_alert" not in st, st.get("last_problem_alert")
    # ... the same again once that is over is a block: 2 h, and Jon is told
    con.execute("UPDATE settings SET value = '0' WHERE key = 'fb_backoff_until:home'"); con.commit()
    asyncio.run(sweep.run())
    st = db.settings(con)
    assert sweep.status(con)["todo"] == before
    assert int(st["fb_backoff_until:home"]) - db.now() > 7000 and st["fb_backoff_level:home"] == "2", st
    assert "last_problem_alert" in st
    FakeFB.wall = False

    # next round starts from the bands the last one ended with, not the defaults
    con.execute("DELETE FROM settings WHERE key LIKE 'fb_backoff%'")
    con.execute("UPDATE sweep_queue SET state = 'done' WHERE state = 'todo'")
    con.commit()
    calls.clear()
    asyncio.run(sweep.run())
    st = sweep.status(con)
    assert st["round"] == 2 and st["searches"] == 9, st
    assert calls[:2] == [("jet ski", (500, 1250)), ("jet ski", (1251, 1999))], calls
    # a full page of listings we already have is not worth splitting again
    assert con.execute("SELECT state FROM sweep_queue WHERE lo = 500").fetchone()[0] == "done"
    # "not seen lately" waits for a full sweep round: 5 days normally, longer after a slow round
    assert scan.stale_after({}) == 5 * 86400
    assert scan.stale_after({"sweep_round_secs": str(6 * 86400)}) == 9 * 86400
    assert scan.stale_after({"sweep_round_started": str(db.now() - 30 * 86400)}) == 14 * 86400
    assert con.execute("SELECT backlog FROM listings WHERE ext_id = '100'").fetchone()[0] == 1   # flag is kept
    assert con.execute("SELECT COUNT(*) FROM sweep_queue WHERE round = 1").fetchone()[0] == 0
    con.execute("UPDATE searches SET enabled = 1")
    con.commit()


def test_description_arriving_late_gets_the_ad_read_again():
    con = reset([{"parsed": 1, "description": None, "detail_fetched": 0},
                 {"id": "facebook:1", "ext_id": "1", "parsed": 1, "description": "already read", "detail_fetched": 1},
                 {"id": "facebook:2", "ext_id": "2", "parsed": 1, "relevant": 0, "detail_fetched": 0},
                 {"id": "facebook:3", "ext_id": "3", "parsed": 0, "relevant": None, "detail_fetched": 0, "backlog": 1}])
    scan.apply_detail(con, "facebook:0", {"description": "2021 RZR XP 4, 900 miles", "status": "active"}, 10000)
    scan.apply_detail(con, "facebook:1", {"description": "edited text", "status": "active"}, 10000)
    con.commit()
    got = {r["id"]: r["parsed"] for r in con.execute("SELECT id, parsed FROM listings")}
    assert got["facebook:0"] == 0 and got["facebook:1"] == 1, got
    # item pages still to read: not the ad the model already dropped; fresh finds before backlog
    con.execute("UPDATE listings SET detail_fetched = 0, parsed = 1 WHERE id = 'facebook:0'")
    con.commit()
    assert [r["id"] for r in scan.pending_details(con, 10)] == ["facebook:0", "facebook:3"]


def test_review_fixes_2026_10_05():
    """Codex review of the deep-sweep commits: eight findings, one regression each."""
    from unittest.mock import AsyncMock, patch
    from app import score, sweep, web
    from app.equipment import detect

    # 1. alert markers record the row as it was sent, even if another lane changed it meanwhile
    con = reset([{"score": 75, "price": 10000, "listed_at": db.now() - 3 * 3600}])

    async def mutate_during_send(http, row, header=None, ask=True):
        other = db.connect()
        other.execute("UPDATE listings SET price = 7000, score = 90 WHERE id = ?", (row["id"],))
        other.commit(); other.close()
        return True
    with patch.object(notify, "send_listing", mutate_during_send):
        asyncio.run(alerts(con))
    m = con.execute("SELECT alerted_score, alerted_price FROM listings").fetchone()
    assert (m["alerted_score"], m["alerted_price"]) == (75, 10000), dict(m)
    assert con.execute("SELECT price FROM alert_log").fetchone()[0] == 10000
    asyncio.run(alerts(con))                       # the price cut / score jump still alerts
    assert SENT == ["facebook:0"], SENT

    # 2. a paused Facebook never makes Facebook listings stale; Craigslist results don't speak for Facebook
    con = reset([{"last_seen": db.now() - 6 * 86400, "detail_fetched": 1},
                 {"id": "craigslist:1", "ext_id": "1", "source": "craigslist", "last_seen": db.now() - 6 * 86400,
                  "detail_fetched": 1}],
                active_hours="0-24", **{"fb_backoff_until:home": str(db.now() + 7200)})
    item = {"ext_id": "newcl", "url": "https://x.test/i", "title": "cl", "price": 12000, "status": "active"}

    class Lock:
        def close(self):
            pass
    with patch.object(scan, "acquire_fb_lock", AsyncMock(return_value=Lock())), \
         patch.object(scan.craigslist, "search", AsyncMock(return_value=[item])), \
         patch.object(scan.craigslist, "detail", AsyncMock(return_value={"status": "active"})), \
         patch.object(scan, "parse_pending", AsyncMock()), patch.object(scan.geo, "fill", AsyncMock()), \
         patch.object(scan, "send_alerts", AsyncMock(return_value=0)), patch.object(scan.asyncio, "sleep", AsyncMock()):
        asyncio.run(scan.run(force=True))
    got = {r["id"]: r["status"] for r in con.execute("SELECT id, status FROM listings")}
    assert got["facebook:0"] == "active" and got["craigslist:1"] == "gone", got

    # 3. a decimal in a category price limit is stored whole and doesn't crash the alert stage
    con = reset([{"listed_at": db.now() - 3 * 3600, "price": 15000}])
    r = client().put("/api/settings", json={"alert_rules": {"utv4": {"enabled": True, "max_price": "12000.0", "min_year": ""}}})
    assert r.status_code == 200 and db.alert_rules(db.settings(con))["utv4"]["max_price"] == "12000"
    asyncio.run(alerts(con))
    assert SENT == []                              # $15,000 is over the $12,000 limit
    assert client().put("/api/settings", json={"alert_rules": {"utv4": {"max_price": "lots"}}}).status_code == 400

    # 4. equipment is detected again after a late description changes the ad
    con = reset([{"title": "2022 RZR XP 4", "description": None, "equipment": None, "detail_fetched": 0}])
    _family(con)
    score.rescore_all(con)
    before = con.execute("SELECT expected FROM listings WHERE id = 'facebook:0'").fetchone()[0]
    scan.apply_detail(con, "facebook:0", {"description": "Full cab with heat and AC, comes with trailer", "status": "active"}, 10000)
    con.commit()
    assert con.execute("SELECT parsed FROM listings WHERE id = 'facebook:0'").fetchone()[0] == 0

    class Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"response": json.dumps({"category": "utv4", "relevant": True, "family": "RZR XP 4", "year": 2022})}

    class HTTP:
        async def post(self, url, json, **kw):
            return Resp()
    asyncio.run(scan.parse_pending(con, HTTP(), 10, []))
    score.rescore_all(con)
    row = con.execute("SELECT equipment, expected FROM listings WHERE id = 'facebook:0'").fetchone()
    assert "cab" in json.loads(row["equipment"]) and row["expected"] > before, dict(row)

    # 5. malformed model output uses up the retry budget instead of looking like an outage
    con = reset([{"id": f"facebook:{i}", "ext_id": str(i), "title": f"ad{i}", "parsed": 0, "detail_fetched": 1,
                  "first_seen": db.now() - i} for i in range(4)])

    class Bad:
        def __init__(self, bad):
            self.bad = bad

        def raise_for_status(self):
            pass

        def json(self):
            return {"response": json.dumps({"category": "utv4", "relevant": True, "family": [] if self.bad else "RZR XP 4"})}

    class HTTP2:
        async def post(self, url, json, **kw):
            return Bad("Title: ad3\n" not in json["prompt"])
    errors = []
    asyncio.run(scan.parse_pending(con, HTTP2(), 4, errors, concurrency=1))
    assert not any("Ollama down" in e for e in errors), errors
    assert con.execute("SELECT SUM(parsed) FROM listings").fetchone()[0] == 4      # healthy ad3 and the 3 bad ones (family dropped)
    assert con.execute("SELECT family FROM listings WHERE id = 'facebook:3'").fetchone()[0] == "RZR XP 4"
    assert con.execute("SELECT family FROM listings WHERE id = 'facebook:0'").fetchone()[0] is None

    # 6b. a cross-post never prices itself through its twin: both copies value the same
    con = reset([{"title": "2022 RZR XP 4 twin", "price": 20000, "first_price": 20000},
                 {"id": "facebook:1", "ext_id": "1", "title": "2022 RZR XP 4 twin", "price": 20000, "first_price": 20000}])
    _insert(con, [dict(category="utv4", family="RZR XP 4", year=2022, price=p) for p in (15000, 15500, 16000)])
    score.rescore_all(con)
    twins = [dict(r) for r in con.execute("SELECT expected, comps, score FROM listings WHERE title LIKE '%twin' ORDER BY id")]
    assert twins[0] == twins[1] and twins[0]["comps"] == 3, twins

    # 6. eight copies of one listing are one comp
    con = reset([{"title": "2022 RZR XP 4 bargain", "price": 13000, "first_price": 13000}])
    _insert(con, [dict(category="utv4", family="RZR XP 4", year=2022, title="2022 RZR XP 4 Loaded", price=20000) for _ in range(8)])
    score.rescore_all(con)
    row = con.execute("SELECT comps FROM listings WHERE id = 'facebook:0'").fetchone()
    assert (row["comps"] or 0) <= 1, dict(row)

    # 7. disabling a search parks its sweep jobs; deleting it drops them
    con = reset([], active_hours="0-24")
    con.execute("DELETE FROM sweep_queue")
    con.execute("UPDATE searches SET enabled = (query IN ('ranger crew', 'jet ski', 'rzr xp 4'))")
    con.commit()
    sweep.start_round(con, 1)
    con.execute("UPDATE searches SET enabled = 0 WHERE query = 'ranger crew'")
    con.execute("DELETE FROM searches WHERE query = 'jet ski'")
    con.commit()
    calls = []

    class FakePW:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            pass

    class FakeFB(FakePW):
        def __init__(self, *a, **kw):
            pass

        async def search(self, q, *a, **kw):      # one result each, so the empty-run canary doesn't fire
            calls.append(q)
            return [{"ext_id": "s1", "url": "u", "title": "sweep find", "price": 9000, "status": "active"}]
    with patch.object(sweep, "async_playwright", return_value=FakePW()), patch.object(sweep, "Facebook", FakeFB), \
         patch.object(sweep, "pause", AsyncMock()), patch.object(scan, "acquire_fb_lock", AsyncMock(return_value=Lock())):
        asyncio.run(sweep.run())
    assert calls and all(q == "rzr xp 4" for q in calls), calls
    assert con.execute("SELECT COUNT(*) FROM sweep_queue WHERE query = 'jet ski'").fetchone()[0] == 0
    assert con.execute("SELECT COUNT(*) FROM sweep_queue WHERE query = 'ranger crew' AND state = 'todo'").fetchone()[0] > 0
    con.execute("UPDATE searches SET enabled = 1"); con.commit()

    # 8. trailer fields left over from a category switch don't send a UTV through trailer pricing
    con = reset([]); _family(con)
    web._MARKET_CACHE.clear()
    body = {"category": "utv4", "family": "RZR XP 4", "year": 2022, "condition": "good", "miles": 1000}
    normal = client().post("/api/appraise", json=body).json()
    stale = client().post("/api/appraise", json=body | {"len_ft": 16, "axles": 2}).json()
    assert not normal["rough"] and stale["typical"] == normal["typical"] and not stale["rough"], (normal, stale)


def test_route_rechecked_after_lock_wait_and_inf_limits():
    """Opus review 2026-10-05: a pause set while a lane waits for the Facebook lock must stand; inf/nan limits are a 400."""
    from unittest.mock import AsyncMock, patch
    from app import sweep
    con = reset([], active_hours="0-24")
    con.execute("DELETE FROM sweep_queue")
    con.execute("UPDATE searches SET enabled = (query = 'jet ski')")
    con.commit()
    calls = []

    class Lock:
        closed = False

        def close(self):
            Lock.closed = True

    async def lock_after_block(wait, **kw):  # the full scan got blocked while the sweep waited
        c2 = db.connect()
        c2.execute("INSERT OR REPLACE INTO settings(key, value) VALUES ('fb_backoff_until:home', ?)", (str(db.now() + 7200),))
        c2.commit(); c2.close()
        return Lock()

    class FakeFB:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            pass

        async def search(self, q, *a, **kw):
            calls.append(q)
            return []
    with patch.object(scan, "acquire_fb_lock", lock_after_block), patch.object(sweep, "Facebook", FakeFB), \
         patch.object(sweep, "pause", AsyncMock()):
        asyncio.run(sweep.run())
    assert calls == [] and Lock.closed, calls
    assert int(db.settings(con)["fb_backoff_until:home"]) - db.now() > 7000      # the scan's pause is untouched
    con.execute("UPDATE searches SET enabled = 1"); con.commit()

    for bad in ("inf", "nan", "1e999"):
        r = client().put("/api/settings", json={"alert_rules": {"utv4": {"max_price": bad}}})
        assert r.status_code == 400, (bad, r.status_code)


def test_quick_lane_goes_first_and_far_padding_doesnt_split():
    from unittest.mock import AsyncMock, patch
    from app import sweep, geo
    # the sweep waits while the fast lane is waiting; the fast lane gets the lock
    async def race():
        held = await scan.acquire_fb_lock(5)
        q = asyncio.create_task(scan.acquire_fb_lock(10, quick=True))
        await asyncio.sleep(0.2)
        s = asyncio.create_task(scan.acquire_fb_lock(10, yield_to_quick=True))
        await asyncio.sleep(0.2)
        held.close()
        got = await q
        assert not s.done()
        got.close()
        lock = await s                       # marker gone once the fast lane has the lock: the sweep follows
        lock.close()
    asyncio.run(race())

    con = reset([], active_hours="0-24")
    con.execute("DELETE FROM sweep_queue")
    con.execute("UPDATE searches SET enabled = (query = 'jet ski')")
    con.execute("INSERT OR REPLACE INTO geocache VALUES ('Ames, IA', 42.03, -93.62)")
    con.commit()
    far = [{"ext_id": f"f{i}", "url": "u", "title": f"ski {i}", "price": 900, "location": "Ames, IA",
            "listed_at": db.now() - 86400 * 30, "status": "active"} for i in range(15)]

    class FakeFB:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            pass

        async def search(self, q, *a, price=None, **kw):
            return far if price == (500, 1999) else [far[0]]

    class Lock:
        def close(self):
            pass
    with patch.object(scan, "acquire_fb_lock", AsyncMock(return_value=Lock())), patch.object(sweep, "Facebook", FakeFB), \
         patch.object(sweep, "pause", AsyncMock()):
        asyncio.run(sweep.run())
    assert con.execute("SELECT state FROM sweep_queue WHERE lo = 500").fetchone()[0] == "done"   # full, but all far away
    assert con.execute("SELECT COUNT(*) FROM listings WHERE location = 'Ames, IA'").fetchone()[0] == 15  # still kept
    con.execute("UPDATE searches SET enabled = 1"); con.commit()

    # geocoder prefers the town over a county of the same name
    calls = []

    class R:
        status_code = 200

        def __init__(self, hit):
            self.hit = hit

        def raise_for_status(self):
            pass

        def json(self):
            return self.hit

    class H:
        async def get(self, url, params):
            calls.append(params.get("featureType"))
            return R([{"lat": "45.42", "lon": "-94.05"}] if params.get("featureType") else [{"lat": "47.56", "lon": "-95.37"}])
    with patch.object(geo.asyncio, "sleep", AsyncMock()):
        assert asyncio.run(geo.lookup(H(), "Clearwater, MN")) == (45.42, -94.05) and calls == ["settlement"]


def test_buy_box():
    from app import buybox, digest
    t = db.now() - 3 * 3600
    base = dict(listed_at=t, score=90, price=12000, expected=20000, year=2021, miles=1500, family="RZR XP 4")
    con = reset([dict(base),                                                                     # inside the box
                 dict(base, id="facebook:1", ext_id="1", title="old", year=2018),                 # too old
                 dict(base, id="facebook:2", ext_id="2", title="far", location="Ames, IA"),       # too far
                 dict(base, id="facebook:3", ext_id="3", title="worn", miles=9000),               # too many miles
                 dict(base, id="facebook:4", ext_id="4", title="unknown use", miles=None),        # unknown miles pass
                 dict(base, id="facebook:5", ext_id="5", title="ranger", family="Ranger Crew 1000"),   # not a picked model
                 dict(base, id="facebook:6", ext_id="6", title="doubt", miles=9000,            # 9,000 since a rebuild: at least that
                      usage_doubt="the ad only mentions 9,000 miles since a repair")],
                alert_min_pct="20", alert_min_usd="1500")
    con.execute("INSERT OR REPLACE INTO geocache VALUES ('Ames, IA', 42.03, -93.62)")
    con.commit()
    rule = {"enabled": True, "fresh": False, "digest": True, "models": ["RZR XP 4", "Maverick X3 MAX"], "min_year": "2020",
            "max_price": "", "max_miles": "3000", "max_hours": "", "within_mi": "150"}
    r = client().put("/api/settings", json={"alert_rules": {"utv4": rule}})
    assert r.status_code == 200, r.text
    assert db.alert_rules(db.settings(con))["utv4"]["models"] == ["RZR XP 4", "Maverick X3 MAX"]
    assert client().put("/api/settings", json={"alert_rules": {"utv4": dict(rule, models=["Toro TITAN"])}}).status_code == 400
    asyncio.run(alerts(con))
    assert sorted(SENT) == ["facebook:0", "facebook:4"], SENT
    # Ames is ~110 mi away: inside a 150 mi box, outside a 100 mi one
    assert buybox.fits(dict(rule, within_mi="100"), con.execute("SELECT * FROM listings WHERE id='facebook:2'").fetchone(), 110, 100) is False
    # instant off: no Telegram alert, but the digest still lists what's inside the box
    con.execute("UPDATE listings SET alerted_score = NULL, fresh_alerted = NULL"); con.execute("DELETE FROM alert_log"); con.commit()
    client().put("/api/settings", json={"alert_rules": {"utv4": dict(rule, enabled=False)}})
    SENT.clear()
    asyncio.run(alerts(con))
    assert SENT == [], SENT
    con.execute("UPDATE listings SET backlog = 1 WHERE id = 'facebook:4'"); con.commit()   # an old sweep find isn't news
    text = digest.build(con)
    assert ">unknown use<" not in text and "6 new listings" in text, text
    assert ">t0<" in text and ">old<" not in text and ">far<" not in text and ">ranger<" not in text, text


def test_long_lanes_step_aside_for_the_fast_lane_and_listings_feed_is_cached():
    # the full scan holds the lock; the fast lane starts waiting; the full scan's next step hands it over
    async def race():
        full = await scan.acquire_fb_lock(5)
        order = []

        async def quick():
            lk = await scan.acquire_fb_lock(30, quick=True)
            order.append("quick"); await asyncio.sleep(0.3); lk.close()
        q = asyncio.create_task(quick())
        await asyncio.sleep(0.5)
        assert scan.quick_waiting()
        await scan.step_aside(full)           # gives the lock up, waits for the fast lane, takes it back
        order.append("full again")
        await q
        full.close()
        return order
    assert asyncio.run(race()) == ["quick", "full again"]
    assert not scan.quick_waiting()

    con = reset([{"miles": None, "notes": None}])
    c = client()
    r = c.get("/api/listings")
    assert r.status_code == 200 and r.headers["etag"] and "miles" not in r.json()[0], r.json()[0]
    assert c.get("/api/listings", headers={"if-none-match": r.headers["etag"]}).status_code == 304
    assert c.post("/api/listing/facebook:0", json={"notes": "call him"}).status_code == 200
    r2 = c.get("/api/listings", headers={"if-none-match": r.headers["etag"]})
    assert r2.status_code == 200 and r2.json()[0]["notes"] == "call him"


def test_review_batch_2026_10_09():
    """Full-codebase review: stale handling, wall guard, title-only re-reads, price-cut re-alerts,
    the hourly Facebook budget, the sold pull, and the trailer new-price ceiling."""
    from unittest.mock import AsyncMock, patch
    from app import score
    old = db.now() - 10 * 86400
    # a. a Facebook machine nobody has re-seen is NOT marked gone by the calendar; junk and Craigslist still are
    con = reset([{"last_seen": old, "detail_fetched": 1},
                 {"id": "facebook:1", "ext_id": "1", "last_seen": old, "detail_fetched": 1, "relevant": 0},
                 {"id": "craigslist:2", "ext_id": "2", "source": "craigslist", "last_seen": old, "detail_fetched": 1}],
                active_hours="0-24")
    item = {"ext_id": "newcl", "url": "https://x.test/i", "title": "cl", "price": 12000, "status": "active"}

    class Lock:
        def close(self):
            pass
    with patch.object(scan, "acquire_fb_lock", AsyncMock(return_value=None)), \
         patch.object(scan.craigslist, "search", AsyncMock(return_value=[item])), \
         patch.object(scan.craigslist, "detail", AsyncMock(return_value={"status": "active"})), \
         patch.object(scan, "parse_pending", AsyncMock()), patch.object(scan.geo, "fill", AsyncMock()), \
         patch.object(scan, "send_alerts", AsyncMock(return_value=0)), patch.object(scan.asyncio, "sleep", AsyncMock()):
        asyncio.run(scan.run(force=True))
    got = {r["id"]: r["status"] for r in con.execute("SELECT id, status FROM listings")}
    assert got["facebook:0"] == "active" and got["facebook:1"] == "gone" and got["craigslist:2"] == "gone", got
    assert [r["id"] for r in scan.stale_candidates(con, 5)] == ["facebook:0"]      # its page gets checked instead

    # b. a batch ending in failures while a known-live listing outside it won't load either is a wall, not removals
    con = reset([{"id": f"facebook:{i}", "ext_id": str(i), "detail_fetched": 1} for i in range(6)]
                + [{"id": "facebook:control", "ext_id": "control", "detail_fetched": 1, "last_seen": db.now() - 3600}])

    class FB:
        async def detail(self, ext_id):
            return {"status": "active"} if ext_id == "0" else None
    errors = []
    with patch.object(scan.asyncio, "sleep", AsyncMock()):
        asyncio.run(scan.fb_details(con, FB(), con.execute("SELECT id, ext_id, price FROM listings WHERE id != 'facebook:control'").fetchall(), errors))
    assert any("login wall" in e for e in errors), errors
    assert con.execute("SELECT SUM(detail_misses) FROM listings").fetchone()[0] == 0

    # c. backlog finds wait a day for their page before a title-only parse; title-only dismissals are re-read later
    now = db.now()
    con = reset([{"parsed": 0, "detail_fetched": 0, "backlog": 1, "first_seen": now - 2 * 3600},
                 {"id": "facebook:1", "ext_id": "1", "parsed": 0, "detail_fetched": 0, "backlog": 1, "first_seen": now - 25 * 3600},
                 {"id": "facebook:2", "ext_id": "2", "parsed": 0, "detail_fetched": 0, "backlog": 0, "first_seen": now - 2 * 3600}])

    class Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"response": json.dumps({"category": "none", "relevant": False})}

    class HTTP:
        async def post(self, url, json, **kw):
            return Resp()
    asyncio.run(scan.parse_pending(con, HTTP(), 10, []))
    rows = {r["id"]: (r["parsed"], r["title_only"]) for r in con.execute("SELECT id, parsed, title_only FROM listings")}
    assert rows == {"facebook:0": (0, 0), "facebook:1": (1, 1), "facebook:2": (1, 1)}, rows
    assert {r["id"] for r in scan.title_only_candidates(con, 5)} == {"facebook:1", "facebook:2"}
    assert scan.pending_details(con, 5) == [] or all(r["id"] == "facebook:0" for r in scan.pending_details(con, 5))

    # d. an alerted listing alerts again on a real price cut, not on comp drift alone
    con = reset([{"score": 92, "price": 10000, "alerted_score": 92, "alerted_price": 10000, "listed_at": now - 3 * 3600}])
    asyncio.run(alerts(con))
    assert SENT == [], SENT                                                   # nothing changed
    con.execute("UPDATE listings SET score = 100"); con.commit()              # comps moved, price didn't
    asyncio.run(alerts(con))
    assert SENT == [], SENT
    con.execute("UPDATE listings SET price = 9000"); con.commit()             # 10% cut
    asyncio.run(alerts(con))
    assert SENT == ["facebook:0"], SENT

    # e. the hourly Facebook budget is shared and stops the long lanes
    con = reset([{"id": f"facebook:{i}", "ext_id": str(i), "detail_fetched": 0, "parsed": 0} for i in range(3)])
    b = scan.FBBudget(con, reserve=scan.FB_HOURLY_BUDGET - 2)
    assert b.left() == 2
    b.record(); b.record()
    assert b.left() == 0

    class Ok:
        async def detail(self, ext_id):
            return {"status": "active", "description": "x"}
    errors = []
    with patch.object(scan.asyncio, "sleep", AsyncMock()):
        asyncio.run(scan.fb_details(con, Ok(), scan.pending_details(con, 10), errors, budget=b))
    assert con.execute("SELECT SUM(detail_fetched) FROM listings").fetchone()[0] == 0 and "budget" in errors[0], errors

    # e2. ...but the sold pull waits for loads to age out (it holds the lock, so nobody else spends them)
    ticks = []
    async def aging(_s):                         # each minute of waiting, one old load drops out of the hour
        ticks.append(1)
        con.execute("DELETE FROM fb_loads WHERE rowid = (SELECT MIN(rowid) FROM fb_loads)"); con.commit()
    errors = []
    with patch.object(scan.asyncio, "sleep", aging):
        asyncio.run(scan.fb_details(con, Ok(), scan.pending_details(con, 10), errors, budget=b,
                                    wait_until=time.time() + 3600))
    assert not errors and ticks, errors
    assert con.execute("SELECT SUM(detail_fetched) FROM listings").fetchone()[0] == 3
    b.record(); b.record()                       # spent again, and the deadline has already passed: give up
    with patch.object(scan.asyncio, "sleep", AsyncMock()):
        assert asyncio.run(scan.wait_for_budget(b, None, "home", time.time() - 1)) is False

    # f. the sold pull only sends watch alerts
    con = reset([{"score": 95, "price": 5000, "expected": 9000, "listed_at": now - 3 * 3600}])
    asyncio.run(scan.send_alerts(con, None, db.settings(con), watch_only=True))
    assert SENT == []
    asyncio.run(alerts(con))
    assert SENT == ["facebook:0"]

    # g. a used tandem with no stated GVWR is not capped by cheap single-axle new trailers
    fam = "Open utility (rails / mesh sides)"
    def comp(i, price, axles, gvwr):
        return score.Comp((f"n{i}", 2026, price, None, None, None, 16.0, axles, frozenset(), None, None, gvwr, 7.0, (f"n{i}", price)))
    me = {"category": "trailer", "family": fam, "len_ft": 16.0, "axles": 2, "gvwr_lb": None, "width_ft": 7.0}
    singles = {fam: [comp(1, 3295, 1, 2990), comp(2, 3495, 1, 2990), comp(3, 3395, 1, None)]}
    assert score.new_price_for(me, singles)[0] is None
    tandems = {fam: [comp(1, 5300, 2, 7000), comp(2, 5600, 2, 7000), comp(3, 5900, 2, 9990)]}
    assert score.new_price_for(me, tandems) == (5300, 3)
    assert score.new_price_for(me, {fam: tandems[fam][:2]})[0] is None               # fewer than 3: no ceiling


def test_review_followups_2026_10_09():
    """The smaller review findings: twins by seller, just-listed needs a posting time, non-runners aren't
    comps, equipment wording, since-repair limits, JSON-only writes, validation, cache change counter."""
    from app import buybox, equipment, score
    now = db.now()
    # twin suppression: same title + price from a different seller in another town is its own machine
    con = reset([{"title": "2021 Polaris Ranger 1000", "price": 12000, "location": "Anoka, MN", "listed_at": now - 3 * 3600},
                 {"id": "facebook:1", "ext_id": "1", "title": "2021 Polaris Ranger 1000", "price": 12000,
                  "location": "Rochester, MN", "listed_at": now - 3 * 3600},
                 {"id": "craigslist:2", "ext_id": "2", "source": "craigslist", "title": "2021 Polaris Ranger 1000",
                  "price": 12000, "location": "anoka", "listed_at": now - 3 * 3600}])
    asyncio.run(alerts(con))
    assert sorted(SENT) == ["facebook:0", "facebook:1"], SENT       # the Craigslist copy (other site) is the twin
    # just-listed: unknown posting time is not "just listed"
    con = reset([{"score": 60, "listed_at": None, "first_seen": now - 600}], alert_threshold="90")
    con.execute("UPDATE settings SET value = ? WHERE key = 'alert_rules'",
                (json.dumps({"utv4": {"enabled": True, "fresh": True, "digest": True}}),))
    con.commit()
    asyncio.run(alerts(con))
    assert SENT == [], SENT
    # a non-runner's asking price is not a comp
    con = reset([])
    _insert(con, [dict(category="utv4", family="RZR XP 4", year=2022, price=p, red_flags=f) for p, f in
                  ((16000, "[]"), (15500, "[]"), (4000, '["doesn\'t run"]'))])
    assert len(score._comps(con)["RZR XP 4"]) == 2
    # equipment wording
    det = lambda text: equipment.detect({"category": "utv4", "title": "", "description": text, "extras": "[]", "summary": None, "trim": None, "family": "RZR XP 4"})
    assert "cab" in det("full cab enclosure, no cab heater") and "heat" not in det("full cab enclosure, no cab heater")
    assert "plow" not in det("plow ready with mount installed") and "plow" in det("comes with a 72 inch plow")
    assert "trailer" not in det("will deliver with my trailer") and "trailer" not in det("ramps and trailer tie downs")
    assert "trailer" in det("comes with trailer and cover")
    # since-repair miles are a lower bound, so a max still applies; "unusually low" is skipped
    rule = {"max_miles": "3000"}
    assert buybox.fits(rule, {"family": "x", "year": 2022, "price": 1, "miles": 9000, "hours": None,
                              "usage_doubt": "the ad only mentions 9,000 miles since a repair"}, None, 100) is False
    assert buybox.fits(rule, {"family": "x", "year": 2022, "price": 1, "miles": 9000, "hours": None,
                              "usage_doubt": "9,000 miles is unusually low for a 2022"}, None, 100) is True
    # writes must be JSON (a cross-site form post can't be); validation; duplicate search; cache counter
    con = reset([{}])
    c = client()
    assert c.post("/api/listing/facebook:0", data="starred=1", headers={"content-type": "application/x-www-form-urlencoded"}).status_code == 403
    assert c.put("/api/settings", json={"active_hours": "23-6"}).status_code == 400
    assert c.put("/api/settings", json={"active_hours": "6-23"}).status_code == 200
    assert c.put("/api/settings", json={"home_zip": "02134"}).status_code == 200
    assert db.settings(db.connect())["home_zip"] == "02134"
    assert c.post("/api/appraise", json={"category": "utv4", "family": "RZR XP 4", "year": "inf"}).status_code == 400
    assert c.post("/api/searches", json={"query": "ranger crew", "category": "atv"}).status_code == 409
    e1 = c.get("/api/listings").headers["etag"]
    assert c.post("/api/listing/facebook:0", json={"starred": True}).status_code == 200
    e2 = c.get("/api/listings").headers["etag"]
    assert e2 != e1 and c.get("/api/listings").json()[0]["starred"] == 1                  # an edit alone refreshes the feed
    assert c.post("/api/listing/facebook:0", json={"starred": False}).status_code == 200
    assert c.get("/api/listings").headers["etag"] == e1                                    # same data again: same ETag is right


def test_codex_round3_2026_10_09():
    """Codex review of e734d1f: feed revision from every writer, Gone survives a page check,
    a lane that yielded to the fast lane checks its own route, and the installer's rollback."""
    import subprocess
    from app import score
    # a rescore that changes only a note / offer still refreshes the cached feed
    con = reset([{"score": 80, "price": 10000}])
    c = client()
    e1 = c.get("/api/listings").headers["etag"]
    con.execute("UPDATE listings SET usage_doubt = 'the ad only mentions 60 miles since a repair' WHERE id = 'facebook:0'")
    con.commit()
    score.rescore_all(con)
    assert c.get("/api/listings").headers["etag"] != e1
    # a manual Gone is not undone by a page check that was already in flight
    con.execute("UPDATE listings SET status = 'gone', user_gone = 1 WHERE id = 'facebook:0'"); con.commit()
    scan.apply_detail(con, "facebook:0", {"status": "active", "description": "still up"}, 10000); con.commit()
    assert con.execute("SELECT status FROM listings WHERE id = 'facebook:0'").fetchone()[0] == "gone"
    scan.apply_detail(con, "facebook:0", {"status": "sold"}, 10000); con.commit()
    assert con.execute("SELECT status FROM listings WHERE id = 'facebook:0'").fetchone()[0] == "sold"
    # the home-IP browser stops when the home route got paused while it was stepping aside, even with a proxy configured
    con = reset([], fb_proxy="http://u:p@h:1", fb_route="auto")

    async def paused_meanwhile():
        lock = await scan.acquire_fb_lock(5)
        marker = os.path.join(scan.LOCK_DIR, scan.QUICK_WAITING)
        open(marker, "w").close()                    # the fast lane is waiting...

        async def fast_lane_gets_walled():
            await asyncio.sleep(0.3)
            c2 = db.connect()
            c2.execute("INSERT OR REPLACE INTO settings(key, value) VALUES ('fb_backoff_until:home', ?)", (str(db.now() + 7200),))
            c2.commit(); c2.close()
            os.remove(marker)                        # ...ran, got walled, paused the home route, and finished
        asyncio.create_task(fast_lane_gets_walled())
        try:
            await scan.step_aside(lock, "home")
            return "continued"
        except scan.SkipFacebook:
            return "stopped"
        finally:
            lock.close()
    assert asyncio.run(paused_meanwhile()) == "stopped"
    # the installer: every failure after the swap restores the previous release
    r = subprocess.run(["bash", os.path.join(os.path.dirname(__file__), "test_deploy.sh")], capture_output=True, text=True)
    assert r.returncode == 0 and "deploy tests passed" in r.stdout, r.stdout + r.stderr


def test_why_corrections_stages_and_alert_activity():
    from app import score, web
    now = db.now()
    # why: the comps behind the price, each lined up to this machine; the median of that column is the typical
    con = reset([{"title": "2022 RZR XP 4 mine", "price": 13000, "miles": 1500, "year": 2022, "listed_at": now - 3 * 3600}])
    _family(con)
    web._MARKET_CACHE.clear()
    score.rescore_all(con)
    c = client()
    w = c.get("/api/listing/facebook:0/why").json()
    me = con.execute("SELECT expected, comps FROM listings WHERE id = 'facebook:0'").fetchone()
    assert w["asking"]["expected"] == me["expected"] and len(w["asking"]["comps"]) == me["comps"] >= 4, w["asking"]["method"]
    adj = sorted(x["adjusted"] for x in w["asking"]["comps"])
    assert all(x["url"] and x["year"] for x in w["asking"]["comps"]) and "within 1 model year" in w["asking"]["method"]
    assert abs(adj[len(adj) // 2] - me["expected"]) <= max(1, 0.15 * me["expected"])   # (trend blend may move it a little)

    # corrections: applied now, kept through a re-parse, equipment overlay, and clearable
    before = me["expected"]
    r = c.post("/api/correct/facebook:0", json={"miles": 9000, "red_flags": ["needs engine work"], "equipment": ["cab", "heat"]})
    assert r.status_code == 200, r.text
    row = con.execute("SELECT miles, red_flags, equipment, expected, corrected FROM listings, (SELECT 1 corrected) WHERE id = 'facebook:0'").fetchone()
    assert row["miles"] == 9000 and json.loads(row["red_flags"]) == ["needs engine work"] and json.loads(row["equipment"]) == ["cab", "heat"]
    assert row["expected"] != before
    assert c.post("/api/cards", json={"ids": ["facebook:0"]}).json()[0]["corrected"] == 1

    class Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"response": json.dumps({"category": "utv4", "relevant": True, "family": "RZR XP 4", "year": 2022, "miles": 1500})}

    class HTTP:
        async def post(self, url, json, **kw):
            return Resp()
    con.execute("UPDATE listings SET parsed = 0 WHERE id = 'facebook:0'"); con.commit()     # the seller edited the ad
    asyncio.run(scan.parse_pending(con, HTTP(), 5, []))
    score.rescore_all(con)
    row = con.execute("SELECT miles, red_flags, equipment, usage_doubt FROM listings WHERE id = 'facebook:0'").fetchone()
    assert row["miles"] == 9000 and json.loads(row["red_flags"]) == ["needs engine work"] and json.loads(row["equipment"]) == ["cab", "heat"]
    assert c.post("/api/correct/facebook:0", json={"equipment": ["jetpack"]}).status_code == 400
    assert c.post("/api/correct/facebook:0", json={"family": "Toro TITAN"}).status_code == 200    # moves category too
    assert con.execute("SELECT category FROM listings WHERE id = 'facebook:0'").fetchone()[0] == "mower"
    assert c.post("/api/correct/facebook:0", json={}).status_code == 200                           # clear: re-read the ad
    assert con.execute("SELECT COUNT(*) FROM corrections").fetchone()[0] == 0
    assert con.execute("SELECT parsed FROM listings WHERE id = 'facebook:0'").fetchone()[0] == 0

    # stages: a stage stars the listing; purchased / passed stop the watch
    con = reset([{}])
    c = client()
    assert c.post("/api/listing/facebook:0", json={"stage": "contacted"}).status_code == 200
    r = con.execute("SELECT stage, starred, watch_price FROM listings").fetchone()
    assert (r["stage"], r["starred"], r["watch_price"]) == ("contacted", 1, 10000)
    assert c.post("/api/listing/facebook:0", json={"stage": "purchased"}).status_code == 200
    assert con.execute("SELECT starred FROM listings").fetchone()[0] == 0
    assert c.post("/api/listing/facebook:0", json={"stage": "bought"}).status_code == 400

    # alert activity: a skip is explained once a day, a send is logged
    con = reset([{"score": 90, "price": 12000, "expected": 20000, "listed_at": now - 3 * 3600},
                 {"id": "facebook:1", "ext_id": "1", "title": "far", "score": 90, "price": 12000, "expected": 20000,
                  "location": "Ames, IA", "listed_at": now - 3 * 3600}], alert_min_pct="20", alert_min_usd="1500")
    con.execute("INSERT OR REPLACE INTO geocache VALUES ('Ames, IA', 42.03, -93.62)")
    con.execute("UPDATE settings SET value = ? WHERE key = 'alert_rules'",
                (json.dumps({"utv4": {"enabled": True, "fresh": False, "digest": True, "within_mi": "100"}}),)); con.commit()
    asyncio.run(alerts(con)); asyncio.run(alerts(con))
    acts = [dict(a) for a in client().get("/api/alerts").json()]
    got = {(a["listing_id"], a["outcome"]): a["reason"] for a in acts}
    assert got[("facebook:0", "sent")].startswith("deal alert") and got[("facebook:1", "skipped")] == "outside the buy box", got
    assert sum(a["listing_id"] == "facebook:1" for a in acts) == 1          # once, not every run


def test_alert_opener_and_feedback():
    from app import feedback
    con = reset([{"model": "RZR XP 4 1000 Premium", "year": 2022, "price": 14000, "offer_open": 12500, "deal_pct": 0.2,
                  "listed_at": db.now() - 3 * 3600},
                 {"id": "facebook:1", "ext_id": "1", "title": "dealer", "is_dealer": 1},
                 {"id": "facebook:2", "ext_id": "2", "title": "trailer", "category": "trailer", "family": "Open utility (rails / mesh sides)",
                  "model": None, "price": 3000, "deal_pct": 0.05, "offer_rough": 1, "listed_at": db.now() - 5 * 86400}])
    rows = {r["id"]: r for r in con.execute("SELECT * FROM listings")}
    assert notify.seller_message(rows["facebook:0"]) == ("Hi! Is the 2022 RZR XP 4 1000 Premium still available? I'm ready to buy - cash, "
                                                         "and I can come see it today or tomorrow. Would you take $12,500?")
    assert notify.seller_message(rows["facebook:1"]).startswith("Hi, is the") and "out-the-door" in notify.seller_message(rows["facebook:1"])
    assert "I'll bring my truck" in notify.seller_message(rows["facebook:2"])
    cap = notify.listing_caption(rows["facebook:0"])
    assert "✉️ <i>Hi! Is the 2022 RZR XP 4 1000 Premium" in cap and len(cap) <= 1024
    kb = notify.buttons(rows["facebook:0"])["inline_keyboard"][0]
    assert [b["callback_data"] for b in kb] == ["fb:+:facebook:0", "fb:-:facebook:0"] and all(len(b["callback_data"]) <= 64 for b in kb)

    # a tap from our chat is recorded and acted on; one from elsewhere is ignored; the offset moves past everything
    notify.CHAT = "1"
    updates = [{"update_id": 10, "callback_query": {"id": "c1", "data": "fb:+:facebook:0", "from": {"first_name": "Jon"},
                                                    "message": {"message_id": 5, "chat": {"id": 1}}}},
               {"update_id": 11, "callback_query": {"id": "c2", "data": "fb:-:facebook:1", "from": {"first_name": "Jon"},
                                                    "message": {"message_id": 6, "chat": {"id": 1}}}},
               {"update_id": 12, "callback_query": {"id": "c3", "data": "fb:-:facebook:0", "from": {"first_name": "X"},
                                                    "message": {"message_id": 7, "chat": {"id": 999}}}}]
    calls = []

    class R:
        def __init__(self, payload):
            self.payload = payload

        def raise_for_status(self):
            pass

        def json(self):
            return self.payload

    class HTTP:
        async def get(self, url, params=None):
            calls.append(("get", url.rsplit("/", 1)[1], params))
            return R({"ok": True, "result": updates})

        async def post(self, url, data=None):
            calls.append(("post", url.rsplit("/", 1)[1], data))
            return R({"ok": True})
    assert asyncio.run(feedback.poll(con, HTTP())) == 2
    rows = {r["id"]: r for r in con.execute("SELECT id, starred, hidden, watch_price FROM listings")}
    assert (rows["facebook:0"]["starred"], rows["facebook:0"]["hidden"], rows["facebook:0"]["watch_price"]) == (1, 0, 14000)
    assert rows["facebook:1"]["hidden"] == 1
    assert [r["verdict"] for r in con.execute("SELECT verdict FROM feedback ORDER BY ts, rowid")] == ["+", "-"]
    assert db.settings(con)["tg_update_offset"] == "13"
    assert [c[1] for c in calls] == ["getUpdates", "answerCallbackQuery", "editMessageReplyMarkup", "answerCallbackQuery", "editMessageReplyMarkup"]
    assert client().get("/api/listings").json()[0]["feedback"] == "+"
    assert any(a["outcome"] == "feedback" for a in client().get("/api/alerts").json())


def test_trim_values_learned_per_family():
    import json as _j
    from app import score
    rows = []
    for i in range(10):    # Commander MAX: middle at typical, top trims ask 25% more
        rows.append({"id": f"facebook:m{i}", "ext_id": f"m{i}", "family": "Commander MAX", "price": 20000,
                     "expected_pre": 20000, "equipment": "[]"})
        rows.append({"id": f"facebook:t{i}", "ext_id": f"t{i}", "family": "Commander MAX", "price": 25000,
                     "expected_pre": 20000, "equipment": _j.dumps(["top_trim"])})
    con = reset(rows)
    eff = score.equipment_effects(con)
    fam = eff["_family"]["Commander MAX"]["top_trim"]
    assert eff["utv4"]["top_trim"] < fam <= score.TRIM_CAP and fam > 0.15, (eff["utv4"]["top_trim"], fam)
    row = {"id": "x", "year": 2023, "category": "utv4", "deck_in": None, "miles": None, "hours": None,
           "equipment": _j.dumps(["top_trim"])}
    comps = score._comps(con)
    commander = score.expected_price(dict(row, family="Commander MAX"), comps, eff)
    assert "top trim" in (commander[3] or ""), commander


def test_feed_distance_cap_and_offer_notes_on_demand():
    con = reset([{"location": "Ames, IA", "offer_notes": json.dumps(["open low"])},
                 {"id": "facebook:1", "ext_id": "1", "location": "Ames, IA", "starred": 1},
                 {"id": "facebook:2", "ext_id": "2", "location": None, "offer_notes": json.dumps(["walk at 9k"])}],
                feed_max_mi="100")
    con.execute("INSERT OR REPLACE INTO geocache VALUES ('Ames, IA', 42.03, -93.62)"); con.commit()
    c = client()
    ids = sorted(d["id"] for d in c.get("/api/listings").json())
    assert ids == ["facebook:1", "facebook:2"], ids          # far one out; starred and unknown-distance stay
    assert all("offer_notes" not in d for d in c.get("/api/listings").json())
    assert c.get("/api/listing/facebook:2/offer").json() == {"notes": ["walk at 9k"]}
    assert c.put("/api/settings", json={"feed_max_mi": "0"}).status_code == 200
    assert len(c.get("/api/listings").json()) == 3


def test_slim_feed_cards_and_saved_photos():
    import tempfile
    from app import images, web
    fresh = "https://scontent.x.fbcdn.net/a.jpg?stp=x&oe=" + format(db.now() + 86400, "X") + "&_nc=1"
    stale = "https://scontent.x.fbcdn.net/b.jpg?stp=x&oe=" + format(db.now() - 86400, "X") + "&_nc=1"
    assert not images.expired(fresh) and images.expired(stale) and not images.expired("https://images.craigslist.org/c.jpg")
    con = reset([{"image": fresh, "summary": "clean unit", "reasons": json.dumps(["30% under"])},
                 {"id": "facebook:1", "ext_id": "1", "image": stale}])
    c = client()
    feed = c.get("/api/listings").json()
    assert all("image" not in d and "summary" not in d and "reasons" not in d for d in feed)
    assert {"id", "title", "price", "score", "url", "category"} <= set(feed[0])
    full = {d["id"]: d for d in c.post("/api/cards", json={"ids": ["facebook:0", "facebook:1"]}).json()}
    assert full["facebook:0"]["image"] == fresh and full["facebook:0"]["summary"] == "clean unit"
    assert "image" not in full["facebook:1"]                                   # an expired link isn't sent at all
    assert c.post("/api/cards", json={"ids": []}).json() == []

    # the photo cache: fresh links are downloaded once and served from our disk; expired ones are skipped
    images.IMG_DIR = tempfile.mkdtemp()

    class Resp:
        status_code = 200
        headers = {"content-type": "image/jpeg"}
        content = b"\xff\xd8jpegbytes"

    class HTTP:
        calls = []

        async def get(self, url):
            HTTP.calls.append(url)
            return Resp()
    assert asyncio.run(images.cache(con, HTTP())) == 1 and HTTP.calls == [fresh]
    name = con.execute("SELECT img_file FROM listings WHERE id = 'facebook:0'").fetchone()[0]
    assert name == images.file_name("facebook:0")
    card = c.post("/api/cards", json={"ids": ["facebook:0"]}).json()[0]
    assert card["image"] == "/img/" + name
    r = c.get(card["image"])
    assert r.status_code == 200 and r.content == b"\xff\xd8jpegbytes" and "max-age" in r.headers["cache-control"]
    assert c.get("/img/..%2F..%2Fetc%2Fpasswd").status_code == 404 and c.get("/img/" + "0" * 20 + ".jpg").status_code == 404
    assert asyncio.run(images.cache(con, HTTP())) == 0                          # nothing left to fetch
    con.execute("UPDATE listings SET detail_fetched = 1, relevant = 1, score = 90 WHERE id = 'facebook:1'"); con.commit()
    assert [r["id"] for r in scan.photo_candidates(con, 5)] == ["facebook:1"]   # expired link: its page gets re-read
    images.forget(["facebook:0"])
    assert not os.path.exists(os.path.join(images.IMG_DIR, name))


def test_unseen_facebook_listings_are_hidden():
    old = db.now() - 20 * 86400
    con = reset([{"last_seen": old},
                 {"id": "facebook:1", "ext_id": "1", "last_seen": old, "starred": 1},
                 {"id": "craigslist:2", "ext_id": "2", "source": "craigslist", "last_seen": db.now() - 86400},
                 {"id": "facebook:3", "ext_id": "3"}])
    ids = sorted(d["id"] for d in client().get("/api/listings").json())
    assert ids == ["craigslist:2", "facebook:1", "facebook:3"], ids
    assert con.execute("SELECT status FROM listings WHERE id = 'facebook:0'").fetchone()[0] == "active"   # records untouched


def test_photo_cache_reaches_past_expired_links_and_fading_rechecks():
    import tempfile
    from app import images
    stale = lambda i: f"https://scontent.x/{i}.jpg?oe=" + format(db.now() - 86400, "X")
    fresh = "https://scontent.x/ok.jpg?oe=" + format(db.now() + 86400, "X")
    # 30 top scores with expired links, one low score with a working one: the working one gets saved
    con = reset([{"id": f"facebook:{i}", "ext_id": str(i), "score": 90, "image": stale(i)} for i in range(30)]
                + [{"id": "facebook:99", "ext_id": "99", "score": 10, "image": fresh}])
    images.IMG_DIR = tempfile.mkdtemp()

    class Resp:
        status_code = 200
        headers = {"content-type": "image/jpeg"}
        content = b"jpg"

    class HTTP:
        async def get(self, url):
            return Resp()
    assert asyncio.run(images.cache(con, HTTP(), limit=5)) == 1
    assert con.execute("SELECT img_file FROM listings WHERE id = 'facebook:99'").fetchone()[0]

    # fading rechecks: shown listings unseen 2+ days, instant-alert categories first
    now = db.now()
    con = reset([{"id": "facebook:a", "ext_id": "a", "category": "sled", "score": 99, "last_seen": now - 3 * 86400, "detail_fetched": 1},
                 {"id": "facebook:b", "ext_id": "b", "category": "utv4", "score": 60, "last_seen": now - 3 * 86400, "detail_fetched": 1},
                 {"id": "facebook:c", "ext_id": "c", "category": "utv4", "score": 90, "last_seen": now - 3600, "detail_fetched": 1},
                 {"id": "facebook:d", "ext_id": "d", "category": "utv4", "score": 90, "last_seen": now - 30 * 86400, "detail_fetched": 1}])
    con.execute("UPDATE settings SET value = ? WHERE key = 'alert_rules'",
                (json.dumps({"utv4": {"enabled": True}, "sled": {"enabled": False}}),)); con.commit()
    assert [r["id"] for r in scan.fading_candidates(con, 5)] == ["facebook:b", "facebook:a"]


def test_scan_cadence_ranking_digest_cuts_and_trips():
    from unittest.mock import patch
    from app import digest, score, web
    now = db.now()
    # cadence: a daily category isn't due an hour after its last run, and stays out of the fast lane
    con = reset([])
    c = client()
    assert c.put("/api/settings", json={"scan_every": {"mower": 1440, "utv2": 1440}}).status_code == 200
    assert c.put("/api/settings", json={"scan_every": {"mower": 7}}).status_code == 400
    assert c.put("/api/settings", json={"scan_every": {"boats": 60}}).status_code == 400
    every = db.scan_every(db.settings(con))
    assert every["mower"] == 1440 and every["utv4"] == 60 and c.get("/api/settings").json()["scan_every"]["utv2"] == 1440

    # ranking: past about a third under the score tapers and asks for a check; the yardstick is what these sell
    # for when that is known (11/21), so a price under typical asking but above the going price is no deal
    row = {"price": 5000, "is_new": 0, "year": 2022, "strike_price": None, "first_price": 5000, "motivated": 0,
           "miles": None, "hours": None, "category": "utv4", "is_dealer": 0, "seller_type": None, "red_flags": "[]"}
    s32, _, _ = score.score(row, 7353, comps=20)            # 32% under: the top of the scale
    s60, _, why60 = score.score(row, 12500, comps=20)       # 60% under
    assert s32 == 90 and s60 < s32 and any("too good" in w for w in why60), (s32, s60)
    s_sold, pct, why = score.score(dict(row, price=8000), 10000, comps=20, sold_typical=7000)
    s_plain, _, _ = score.score(dict(row, price=8000), 10000, comps=20)
    assert s_sold < 50 < s_plain and pct < 0 and any("over what these sell for" in w for w in why), (s_sold, s_plain, why)

    # digest: a listing cut into deal range yesterday shows under price cuts
    con = reset([{"title": "cut one", "price": 9000, "score": 80, "first_seen": now - 5 * 86400, "listed_at": now - 5 * 86400}])
    con.execute("INSERT INTO price_history VALUES ('facebook:0', ?, 11000)", (now - 5 * 86400,))
    con.execute("INSERT INTO price_history VALUES ('facebook:0', ?, 9000)", (now - 3600,)); con.commit()
    text = digest.build(con)
    assert "Price cuts into deal range" in text and ">cut one<" in text and "was $11,000" in text, text

    # trip: home saved, area moved, back on its own after the date
    con = reset([])

    class Geo:
        status_code = 200

        def json(self):
            return [{"lat": "44.2619", "lon": "-88.4154"}]
    with patch.object(web.httpx, "get", return_value=Geo()):
        bad = client().post("/api/trip", json={"place": "Appleton, WI", "zip": "549", "fb_location": "appleton", "until": "2099-01-01"})
        assert bad.status_code == 400
        tomorrow = __import__("datetime").date.fromtimestamp(now + 86400).isoformat()
        r = client().post("/api/trip", json={"place": "Appleton, WI", "zip": "54911", "fb_location": "Appleton", "until": tomorrow})
        assert r.status_code == 200, r.text
    st = db.settings(con)
    assert (st["fb_location"], st["home_zip"], st["home_lat"]) == ("appleton", "54911", "44.2619")
    assert client().get("/api/status").json()["trip"]["place"] == "Appleton, WI"
    assert not db.end_trip_if_due(con)                                       # not due yet
    t = db.trip(db.settings(con)); t["until"] = now - 1
    con.execute("UPDATE settings SET value = ? WHERE key = 'trip'", (json.dumps(t),)); con.commit()
    assert db.end_trip_if_due(con)
    st = db.settings(con)
    assert st["fb_location"] == "plymouth-mn" and st["home_zip"] == "55446" and "trip" not in st


def test_deleted_listings_are_not_a_facebook_wall():
    from unittest.mock import AsyncMock, patch
    now = db.now()
    # a batch of long-unseen listings (deleted: their pages redirect like a block) + one seen just now
    con = reset([{"id": f"facebook:{i}", "ext_id": str(i), "detail_fetched": 1, "last_seen": now - 10 * 86400} for i in range(5)]
                + [{"id": "facebook:live", "ext_id": "live", "detail_fetched": 1, "last_seen": now - 600}])

    class FB:
        def __init__(self, wall):
            self.wall = wall

        async def detail(self, ext_id):
            if ext_id == "live" and not self.wall:
                return {"status": "active"}
            return None
    batch = con.execute("SELECT id, ext_id, price FROM listings WHERE id != 'facebook:live'").fetchall()
    errors = []
    with patch.object(scan.asyncio, "sleep", AsyncMock()):
        asyncio.run(scan.fb_details(con, FB(wall=False), batch, errors))
    assert not any("login wall" in e for e in errors), errors          # control loaded: these were removals
    assert con.execute("SELECT SUM(detail_misses) FROM listings WHERE id != 'facebook:live'").fetchone()[0] == 5
    errors = []
    with patch.object(scan.asyncio, "sleep", AsyncMock()):
        asyncio.run(scan.fb_details(con, FB(wall=True), batch, errors))
    assert any("login wall" in e for e in errors), errors              # the control failed too: a real wall

    # 11/12 false pause: 28 of 52 pages failed with loads mixed in between, and the one control page had just sold
    con = reset([{"id": f"facebook:{i}", "ext_id": str(i), "detail_fetched": 1, "last_seen": now - 10 * 86400} for i in range(8)]
                + [{"id": f"facebook:live{i}", "ext_id": f"live{i}", "detail_fetched": 1, "last_seen": now - 600 - i} for i in range(3)])

    class Mixed:
        def __init__(self, up, dead_controls=()):
            self.up, self.dead, self.asked = up, dead_controls, []

        async def detail(self, ext_id):
            self.asked.append(ext_id)
            return {"status": "active"} if ext_id in self.up or (ext_id.startswith("live") and ext_id not in self.dead) else None
    batch = con.execute("SELECT id, ext_id, price FROM listings WHERE id NOT LIKE 'facebook:live%' ORDER BY ext_id").fetchall()
    errors, fb = [], Mixed(up={"7"})                 # seven removed, then the last page loads: no wall, no control needed
    with patch.object(scan.asyncio, "sleep", AsyncMock()):
        asyncio.run(scan.fb_details(con, fb, batch, errors))
    assert not errors and not any(x.startswith("live") for x in fb.asked), (errors, fb.asked)
    assert con.execute("SELECT SUM(detail_misses) FROM listings").fetchone()[0] == 7
    errors, fb = [], Mixed(up={"0"}, dead_controls={"live0"})      # ends on 7 failures, first control just sold, second loads
    with patch.object(scan.asyncio, "sleep", AsyncMock()):
        asyncio.run(scan.fb_details(con, fb, batch, errors))
    assert not errors and fb.asked[-2:] == ["live0", "live1"], (errors, fb.asked)
    errors, fb = [], Mixed(up={"0", "1"}, dead_controls={"live0", "live1", "live2"})     # a real wall after two pages
    with patch.object(scan.asyncio, "sleep", AsyncMock()):
        tail = "SELECT SUM(detail_misses) FROM listings WHERE ext_id IN ('2', '3', '4', '5', '6', '7')"
        before = con.execute(tail).fetchone()[0]
        asyncio.run(scan.fb_details(con, fb, batch, errors))
    assert any("login wall" in e for e in errors), errors
    assert con.execute(tail).fetchone()[0] == before      # walled pages are not counted as removals


def test_walled_browser_session_is_renewed_not_paused():
    """11/12 14:27: after ~80 item pages in one session Facebook answered every page with the login screen, while a
    new browser read the same listings minutes later. A clean session is tried before Facebook is paused."""
    from unittest.mock import AsyncMock, patch
    now = db.now()
    con = reset([{"id": f"facebook:{i}", "ext_id": str(i), "detail_fetched": 1, "last_seen": now - 86400} for i in range(12)]
                + [{"id": "facebook:live", "ext_id": "live", "detail_fetched": 1, "last_seen": now - 600}])

    class Session:
        """Reads 6 pages per session, then walls everything until fresh() is called."""
        def __init__(self, can_renew=True):
            self.loads, self.renewed, self.can_renew = 0, 0, can_renew

        async def detail(self, ext_id):
            self.loads += 1
            return {"status": "active"} if self.loads <= 6 else None

        async def fresh(self):
            self.renewed += 1
            if self.can_renew:
                self.loads = 0
    batch = con.execute("SELECT id, ext_id, price FROM listings WHERE id != 'facebook:live' ORDER BY CAST(ext_id AS INT)").fetchall()
    errors, fb = [], Session()
    with patch.object(scan.asyncio, "sleep", AsyncMock()):
        asyncio.run(scan.fb_details(con, fb, batch, errors))
    assert not errors and fb.renewed >= 1, (errors, fb.renewed)              # renewed mid-batch and carried on
    errors, fb = [], Session(can_renew=False)                                # a new session doesn't help: a real block
    with patch.object(scan.asyncio, "sleep", AsyncMock()):
        asyncio.run(scan.fb_details(con, fb, batch, errors))
    assert any("login wall" in e for e in errors), errors


def test_cool_off_before_facebook_is_paused():
    """11/13: known-live listings failed right after a long batch but read fine minutes later. Wait and re-test."""
    from unittest.mock import AsyncMock, patch
    now = db.now()
    con = reset([{"id": f"facebook:{i}", "ext_id": str(i), "detail_fetched": 1, "last_seen": now - 86400} for i in range(6)]
                + [{"id": f"facebook:live{i}", "ext_id": f"live{i}", "detail_fetched": 1, "last_seen": now - 600 - i} for i in range(3)])

    class Throttled:
        """Everything fails until the session has been renewed `after` times (the last renewal follows the cool-off)."""
        def __init__(self, after):
            self.renewed, self.after, self.last_miss = 0, after, None

        async def detail(self, ext_id):
            if ext_id.startswith("live") and self.renewed >= self.after:
                return {"status": "active"}
            self.last_miss = {"ext_id": ext_id, "login": True}
            return None

        async def fresh(self):
            self.renewed += 1
    batch = con.execute("SELECT id, ext_id, price FROM listings WHERE id NOT LIKE 'facebook:live%'").fetchall()
    sleeps = AsyncMock()
    errors, fb = [], Throttled(after=3)          # renewals: after 3 misses, before the controls, after the cool-off
    with patch.object(scan.asyncio, "sleep", sleeps):
        asyncio.run(scan.fb_details(con, fb, batch, errors))
    assert not errors, errors
    assert any(c.args and c.args[0] == scan.COOL_OFF_SECS for c in sleeps.call_args_list)
    assert con.execute("SELECT COALESCE(SUM(detail_misses), 0) FROM listings").fetchone()[0] == 0     # throttled, not removed
    errors, fb = [], Throttled(after=99)         # still unreadable after the cool-off: a real block
    with patch.object(scan.asyncio, "sleep", AsyncMock()):
        asyncio.run(scan.fb_details(con, fb, batch, errors))
    assert any("login wall" in e for e in errors), errors


def test_controls_come_from_outside_the_batch():
    """11/14: the most recently seen listings are the batch itself (reading a page stamps it), so the old check
    found no control, tried nothing and paused Facebook. Six false pauses in three days."""
    from unittest.mock import AsyncMock, patch
    now = db.now()
    # 20 listings in the batch, all stamped just now (the last 4 are deleted); one live listing seen 2 hours ago
    con = reset([{"id": f"facebook:{i}", "ext_id": str(i), "detail_fetched": 1, "last_seen": now} for i in range(20)]
                + [{"id": "facebook:other", "ext_id": "other", "detail_fetched": 1, "last_seen": now - 7200}])

    class FB:
        def __init__(self):
            self.asked = []

        async def detail(self, ext_id):
            self.asked.append(ext_id)
            return None if ext_id in ("16", "17", "18", "19") else {"status": "active"}
    batch = con.execute("SELECT id, ext_id, price FROM listings WHERE id != 'facebook:other' ORDER BY CAST(ext_id AS INT)").fetchall()
    errors, fb = [], FB()
    with patch.object(scan.asyncio, "sleep", AsyncMock()):
        asyncio.run(scan.fb_details(con, fb, batch, errors))
    assert not errors and fb.asked[-1] == "other", (errors, fb.asked[-3:])        # the control was actually loaded
    assert con.execute("SELECT SUM(detail_misses) FROM listings").fetchone()[0] == 4
    # nothing outside the batch to test with: can't tell, so no pause
    con = reset([{"id": f"facebook:{i}", "ext_id": str(i), "detail_fetched": 1, "last_seen": now} for i in range(20)])
    batch = con.execute("SELECT id, ext_id, price FROM listings ORDER BY CAST(ext_id AS INT)").fetchall()
    errors = []
    with patch.object(scan.asyncio, "sleep", AsyncMock()):
        asyncio.run(scan.fb_details(con, FB(), batch, errors))
    assert not errors, errors


def test_car_titles_skip_the_page_read():
    con = reset([])
    item = lambda i, title: {"ext_id": str(i), "url": "u", "title": title, "price": 9000, "location": "Anoka, MN"}
    titles = ["2024 Ram 1500 Classic Crew Cab · Laramie", "2013 Ford F-150", "2014 Honda Accord · LX Sedan 4D",   # cars
              "2021 Polaris Ranger Crew XP 1000", "2022 Honda Pioneer 1000-5", "2013 Ford F-150 with 16ft trailer",
              "1500 Sportsman"]                                                                                   # keep
    for i, t in enumerate(titles):
        scan.upsert(con, "facebook", item(i, t))
    con.commit()
    waiting = {r["id"] for r in scan.pending_details(con, 50)}
    assert waiting == {f"facebook:{i}" for i in range(3, 7)}, waiting
    r = con.execute("SELECT parsed, relevant, summary FROM listings WHERE id = 'facebook:0'").fetchone()
    assert (r["parsed"], r["relevant"]) == (1, 0) and "Car or truck" in r["summary"], tuple(r)
    assert not scan.title_only_candidates(con, 50)       # never queued for a second look either
    scan.upsert(con, "craigslist", item(9, "2013 Ford F-150"))   # Craigslist pages cost no Facebook budget
    con.commit()
    assert con.execute("SELECT parsed FROM listings WHERE id = 'craigslist:9'").fetchone()[0] == 0


def test_trailer_fast_lane_trim_migrates_existing_searches():
    con = reset([])
    con.execute("UPDATE searches SET quick = 1 WHERE category = 'trailer'")          # how .82 looked before 11/27
    con.execute("UPDATE searches SET quick = 1 WHERE query = 'kawasaki teryx4'")     # a UTV search Jon switched on
    con.execute("UPDATE settings SET value = '8' WHERE key = 'seed_version'"); con.commit()
    db.init()
    q = {r[0] for r in con.execute("SELECT query FROM searches WHERE category = 'trailer' AND quick = 1")}
    assert q == {"tandem axle trailer", "utility trailer", "flatbed trailer", "18 ft trailer"}, q
    assert con.execute("SELECT enabled FROM searches WHERE query = 'enclosed trailer'").fetchone()[0] == 1   # still runs hourly
    assert con.execute("SELECT quick FROM searches WHERE query = 'kawasaki teryx4'").fetchone()[0] == 1      # other categories untouched


def test_facebook_budget_halves_after_a_pause():
    con = reset([])
    full = scan.FBBudget(con, lane="quick").left()
    assert full == scan.LANE_ALLOWANCE["quick"], full
    con.execute("INSERT OR REPLACE INTO settings(key, value) VALUES ('fb_backoff_until:home', ?)", (str(db.now() - 3600),))
    con.commit()                                             # a pause that ended an hour ago: half speed
    assert scan.FBBudget(con, lane="quick").left() == int(scan.LANE_ALLOWANCE["quick"] * scan.RECOVERY_SHARE)
    assert scan.FBBudget(con).left() == int(scan.FB_HOURLY_BUDGET * scan.RECOVERY_SHARE)
    con.execute("UPDATE settings SET value = ? WHERE key = 'fb_backoff_until:home'", (str(db.now() - scan.RECOVERY_SECS - 60),))
    con.commit()                                             # ...and full speed again 6 h later
    assert scan.FBBudget(con, lane="quick").left() == full


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
            print("ok", name)
