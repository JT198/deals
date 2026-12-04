# Deal Finder - to do

Running list. Update it with every change (done items move to the bottom with the date).
Live site: https://deals.alerolabs.ai · code on .76 at /home/jon/dev/deals · `./deploy.sh` (tests, then swap, rollback on failure).

## Needs Jon

- [ ] **Buy box**: set a max price for 4-seat UTVs and zero-turns (Setup -> Buy box); pick models once decided.
      Instant alerts are only as good as the box.
- [ ] **Use the signals**: Star / Fix / Hide on the dashboard, 👍 / 👎 under Telegram alerts. The 10/12 tuning
      works off these; as of 10/10 there are 3 stars and nothing else.
- [ ] Cloudflare Access: deals app Session Duration 24 h -> 1 month (and Global session timeout); optionally add
      Google login so it's one tap instead of an emailed code.
- [ ] Facebook app: saved-search notifications for the top 2-3 models (instant, free, within Facebook's rules).
- [ ] Which categories to pause: Jon said not yet (11/27). For when it comes up (boats would need the room): of
      ~1,540 listing pages read a day, snowmobiles take 315, ATVs 164, mowers 37, 3-wheelers 33, jet skis 24.

## Photo check (tested 11/27: the local model is not good enough)

- [ ] Jon's call: a stronger (paid) vision model for one question - "is there a back row of seats?" - on the
      ~130 listings whose ad doesn't say, a few new ones a day. The local model (qwen3.8 27b, already loaded on
      .76) failed the test on 320 photos of machines whose ads do say: it called 36% of the 2-seaters 4-seaters,
      "confident" (confident "two rows" right 70% of the time, "one row" 81%; full-size photos no better than
      thumbnails). Until then the card flags these and Jon looks at the photo. Never score damage from photos.

## Next scoring check (~10/26)

- [ ] Re-run the outcome study (fresh private listings, sold/pending within 3 days by score band) on two more weeks.
- [ ] Mowers: off-season in October, so cheap ones sit; re-check in spring before trusting mower scores.
- [ ] Sea-Doo touring (GTX / Explorer / FishPro in one family) and 2026 Ski-Doo price newer-below-older; split families?
- [ ] Toro LX500 (a lawn tractor) was filed as a TimeCutter zero-turn - check mower family rules.

## Build ideas (ordered)

- [ ] From the 11/14 review, not built: Market tab has no sub-model picker; 1,774 Facebook listings wait for their
      item page while the fast lane re-runs searches every 10 minutes (UTV deals take a median 12.9 days to sell, so
      slowing the fast lane to free page budget is worth a look); 33% of live listings have no saved photo.
- [ ] Next check ~12/11: the outcome study again (as on 11/26); find speed at 100-150 mi with more listings (n=6 on
      11/27); whether any new 4-seat box listing reached the alert bar (none in 11/21-11/27).
- [ ] Mowers: 54% of ads give no model year, so they are compared across all years (score already damped).
      Series matching (11/11) cut false "Great"s 61 -> 32; a year guess from the model number would be next.
- [ ] Reposts under a different title (the same trailer as "Trailer" and "2013 Tandem Axle cargo/utility trailer",
      128 and 166 days up) still show as two cards; `score.machine_key` could fold those too.
- [ ] Seat rule follow-ups (11/21): listings re-priced as the 2-seat model still sit in the 4-seat family for the
      sold ratio and the Market tab; "Mule (2-seat)" is one family for small Mules and the full-size Pro-FX / FXR
      (those look 30%+ overpriced); a few typos still slip ("ranger grew").
- [ ] RZR Pro S 4 sits in the Turbo R 4 family (4 same-age comps); give it its own family once ~15 are listed.
- [ ] Ask the model for the price written in the ad text, to recover "$1" / "$123" placeholder listings.
- [ ] Dealer websites as a new-price source for trailers (Marketplace only shows dealers who post there).
- [ ] Cap starred page re-checks (every full scan today) once the shortlist grows.

## Known small issues (from the 10/9 review, not fixed)

- [ ] `parse.py` and the ad writer in `web.py` send `keep_alive: "30m"`. On .76 the model is pinned (Forever), and
      every call from here turns that into a 30-minute timer. The keepwarm cron there reloads it if it ever lapses
      (26 s on Qwen4), so it only matters if this box goes quiet. Sending -1, or nothing, would leave the pin alone.
- [ ] `usage_adjusted` is inferred from the note text (minor double count on tiny adjustments).
- [ ] `rescore_all` runs one long write transaction (~5 s on 16k listings); fine today, watch it.
- [ ] Craigslist `detail` never returns None, so `record_miss` for Craigslist is dead code.
- [ ] Facebook budget 170/h since 11/27 (fast lane 60, full scan 85, sweep 25). History: blocked 10/01 at ~410/h,
      10/11 at the 300 cap, then none for 12 days at 220 until 11/27 (3 blocks after every hour had hit the cap since
      ~11/16 - ring-city searches + buy-box re-checks). Note: Setup's "Test home" lifts a pause when one search loads,
      which on 11/27 put the scanner straight back at full speed and into another block within the hour.
      11/28: 170 held 06:37-17:40, then walled again 17:40 / 18:20 / 18:40 (evening, both days ~6:30 pm - shared home
      IP?). Each resume straight to full speed was re-walled fast (11/27 22:33 -> 8 h, the 11/28 sold pull got 0), so
      after any pause every lane now runs at half budget for 6 h (`RECOVERY_SHARE` / `RECOVERY_SECS`).
      NEXT (needs Jon): TorGuard HTTP proxy in Setup -> Facebook proxy, route 'auto' -> scanning moves to the proxy
      while the home IP is paused. After that, if the home IP keeps getting walled: an evening (5-11 pm) budget cut.

## Done

- 12/4 The stack moved to Qwen4 (`qwen4:35b-a3b-64k`, a trial; `switch-model.sh` on .76 now sets this box's
  `OLLAMA_MODEL` and restarts the dashboard). Read-only A/B on 64 distinct ads, 8 categories, against the parses
  qwen3.8 had stored: thinking off (what the parser sent) = 1.2 s per ad (qwen3.8: 4.5 s) but blanks where the ad
  only implies the answer (seats, cc, turbo) and trailer mistakes (1 axle on "3500# Axles, 7K"; a 7-wide filed as
  "car hauler (8.5 wide)"; year + make dropped on "2026 CFMOTO CFORCE 600"). Thinking "low" = 2.8 s per ad and
  those come out right; Qwen4 was also better than qwen3.8 on vintage sleds and 2-stroke Sea-Doos. So
  `parse.think_for()` now sends "low" on Qwen4 and False on older models (`OLLAMA_THINK` in .env overrides).
  Listings first seen during the thinking-off window (from 11:07) were re-parsed with `reparse --since`.
  `reparse` now also re-applies hand corrections, as the scan does.
- 11/28 Half Facebook budget for 6 h after any pause (re-walls right after resuming).
- 11/27 Facebook blocked 3x (12:11, 13:11, 18:30) -> hourly budget 220 -> 170. Jet skis / 3-wheelers were NOT the load
  (16 / 10 of ~5,400 daytime page reads in a week, both on daily scans); cars and pickups were: Facebook mixes them into
  the searches and ~23% of rejected page reads went to them. `scan.car_title` now records a clear car / truck title
  (body style, or make + model, and no powersports word) as not relevant at insert: no page read, no AI call.
  0 false skips over 21,602 relevant listings (30 days). Trailers are the other big daytime user (~30%).
- 11/27 Trailer fast lane 11 -> 4 searches (tandem axle, utility, flatbed, 18 ft: the terms whose matches most often
  fit a 4-seat UTV; 30 days: 249 of ~7,200 trailers were private + UTV-fit). The other 7 run hourly with the full scan.
  Fast lane slice 10 -> 8 searches per run: 18 box searches, each every ~22 min (UTV searches were every ~25).
- 11/27 **Layout: what is new first** (Jon picked option A of two mock-ups,
  https://claude.ai/artifact/9cJbhPi3q3GLq5Abv8cXeq). The top of My buy box had been the same four cards for weeks
  (listed 23-117 days, three already alerted, one pending). Now: a "New since you last looked" strip leads the
  page - listings that entered the box and ones whose price was cut since the last visit from that browser
  (`PREV_VISIT`), best score first, 8 before "Show all", compact cards with Star / Hide; "Mark all as seen" clears
  it; a slim "nothing new" line otherwise. Sections are "<category>: best in your box" with how many score 60 or
  better. Listings with a sale pending, or whose page would not load, sit in a "Pending or may be sold" bar at the
  end of their section (Show opens them). Only My buy box changed; category views are as before.
  Jon's other answers: no categories paused yet; the 4-seat alert bar stays at 70.
  Checked in a browser on .76 through an ssh tunnel to the private copy on .82 (playwright-core from
  alerolabs/apps/ag) - no browser on .82.
- 11/27 Round after "any other recommendations?" (Jon: do them all; he is thinking about which categories to pause).
  **Cards** say what the site takes the machine to be ("Priced as Polaris Ranger Crew 1000" under a title like
  "2022 1000 crew"; "Model not recognised" when there is no family). **Trailer included**: a machine sold with its
  trailer gets a tag and a "Comes with a trailer" filter (feed field `with_trailer`; 5 in the 4-seat box today).
  **"Posted N×" never showed** since 11/21: the page already merges copies itself into `d.copies` (a list) and
  that overwrote the feed's count of the same name - the feed field is now `posted` and the chip adds both.
  **Facebook pause.** 12:14 a fast-lane run got nothing from every search -> 2 h pause + Telegram; at 12:22 the
  Setup test read Facebook normally (24 results) and lifted it. It fired in the minute I ran a screenshot browser
  on .82 (2 cores, 3 GB) - likely my doing, not proven; nothing recorded what the search pages looked like. Now:
  the first empty run is a 15-minute look-again with no Telegram, a repeat is 2 h / 4 h / 8 h with one
  (`FB_BACKOFF_HOURS`, `SHORT_PAUSE`); walls.jsonl records the last search page (url, title, login redirect, size)
  and the machine's free memory and load. Rule for me: no browser on .82 while a scan lane is running.
  **Photo seat check: tested, not built** (see "Photo check" above). **Trailer box** distance 150 -> 75 mi.
  Layout mock-ups (what is new first, pending lower) published for Jon to pick from. Tests 91.
- 11/27 The "check ~11/28" from the 11/21 round, run a day early (no code change; everything kept as is).
  (1) **Find speed, 4-seat box** (Facebook, private): posted 11/21-11/27 n=20, 85% first seen within 6 h, median
  0.8 h, 90th pct 16 h (11/16-11/21: n=13, 46%, 6.2 h, 44 h). 100-150 mi out: 5 of 6 within 6 h, median 2.4 h,
  worst 10 h (before the ring cities: 1 of 7, median 24 h, worst 58 h). Small numbers; same direction everywhere.
  (2) **Removal after 2 unreadable pages**: 751 confirmed gone, 2 recovered (0.3%); none of 4,283 listings marked
  gone since 11/21 was seen again by a search. Stays at 2.
  (3) **Page loads** ~200/h against the 220 cap (full scan 115, fast lane 60, sweep 24; `fb_loads` only keeps the
  last couple of hours); no Facebook pause or login wall since 11/14, the only run errors are the budget notes.
  **Freshness** at noon: trailer box 11 cards, all confirmed within 6 h (median 4.4 h); 4-seat box 16 cards, 14
  within 6 h, worst 6.8 h (11/21: medians 37 h and 10.6 h). 69 shown cards due (was 269).
  (4) **Going-price ratios** unchanged: utv4 0.91 (n=454), utv2 0.84, atv 0.77, mower 0.74, trailer 0.67, sled
  0.78, pwc 0.76, trike 0.60.
  (5) **Small issues at 75+**: sold or pending within 7 days 32% (n=38) vs 25% for clean ones (n=52) - rough (old
  and new score scale mixed), but no sign they sell worse.
  (6) **Seat rule**: 130 live listings priced as the 2-seat model, 12 new since 11/21, all 12 read: General XP
  1000, Wildcat XX, RZR 800, Defender 6x6 / Limited, Ridge, Mule Pro-FX / FXR, 2-seat Xpedition, a non-Crew
  NorthStar. No real 4-seater among them.
  **Alerts**: one in six days - a trailer listed since June whose $100 price cut restarted its age clock (60 -> 91).
  Checked whether that restart is right: after a 3%+ cut, listings 30-90 days old sell 10-12% in the next 14 days
  (3-4% without a cut), 90+ days old 4-8% (1-2% without) - about what an ordinary week-old listing does (6-7%).
  The restart stays. No 4-seat alert: see "Needs Jon".
- 11/26 Scoring check (2 weeks after the 11/11 sub-model changes; no code change). Method: two copies of the live
  DB re-scored with today's code over EVERY status (rescore_all only touches live listings, so sold ones carry
  older scoring), sub-model matching on vs off (`variant` stubbed to None); cohort = private used listings posted
  since 11/11 and first seen within a day, outcome = sold/pending within N days of posting.
  Sub-model matching ranks slightly better: chance a sold listing outscores an unsold one 0.645 vs 0.624 at 3 d
  (UTV/ATV/jet ski/mower, n=810, 90% range of the gain 0.000 to +0.046), 4-seat UTVs 0.626 vs 0.576 at 7 d (n=51,
  only 6 sold). Promoted listings (score +5 or more with it, n=194, was 28): inside the band they landed in they
  sell like everyone else there (60-74: 11% vs 13% at 3 d, 33% vs 25% at 7 d). Promoted AND demoted listings both
  sell ~2x the unchanged ones - they are the popular families (Sportsman, Ranger, Outlander), not a scoring effect.
  Going price bands, 3 d sold: 20%+ under 19.5%, 8-20% 18.1%, 0-8% under 14.0%, over 6.5-6.8%, no going price 12.6%.
  Inside 20%+: 20-35% under sells best (23.9% 3 d, 33% 7 d); 35%+ under sells less (16.7% / 25%) and 62% of it is
  red-flagged - the "too good" taper past 35% is right. Keep everything as is.
- 11/21 Review round ("review this site and make it even better"). Measured first, then built:
  **Going price.** "Typical" is the middle of every asking price, and most of those are listings that sit: the ones
  that sold had been asking 6-11% under typical (4-seat UTVs), 19-29% under (ATVs), 26-38% under (trailers); listings
  still up after a month sat 3-14% over it. Every listing is now measured against what comparable ones sold for:
  typical asking x the ratio the sold ones of its family asked (`score.sell_ratios`: family with 5+ sold, shrunk
  toward the category; category needs 15; 11/21 ratios utv4 0.91, utv2 0.83, atv 0.76, trailer 0.68). Scale:
  50 = priced like the ones that sell, 60 = 8% under, 75 "Great" = 20% under, top 90 at 32%; "too good" past 35%.
  Listings priced at the going price sell 18-28% of the time in 14 days, 8%+ over it half as often. Cards, table,
  map, Why panel, digest and Telegram say "going price"; `expected` is still typical asking, `expected_sold` the
  going price, `deal_pct` is against the going price. The old per-listing sold-comp pricing is gone.
  **Reach.** Facebook ignores the radius when logged out (150 mi returned the same 24 listings as 100; even 40 did):
  a search shows what is near the city in its address. Ring-city searches (`settings.fb_ring`: duluth, brainerd-mn,
  alexandria-mn, willmar-mn, marshall-mn, mankato, rochester-mn, eau-claire-wi, hayward-wi; slugs are "city-st")
  run each instant category's `ring` queries every 3 h, 6 per full scan, keeping results within the buy box + 25 mi.
  7 of the 13 new 4-seat box listings since 11/16 were 100-150 mi out and found 6-58 h late.
  **Page budget.** A pending listing that was then deleted was never marked gone (18 stuck, re-tried every scan,
  one 532 times): fixed + cleaned up. Each lane has its own hourly share (`LANE_ALLOWANCE` quick 70 / full 115 /
  sweep 30; sweep 200 at night) - on 11/16 I had left the full scan ~10 loads/h for re-checks. Removal after 2
  unreadable pages (was 3); `settings.miss_recovered` / `miss_confirmed` keep score. Re-check order: starred, shown
  cards, then suspects. **Models.** Polaris Xpedition is its own family (5-seat + 2-seat; 143 live), searched and in
  the buy box. Age fade continues past 2x its span (a "deal" had been up 470 days). Tests 88.
  Since 11/14: no Facebook pause, 133 dead Great cards removed by the re-checks, trailers found in a median 0.3 h.
  **Title before the AI's text.** A "2022 Polaris General XP" stayed a Ranger because the AI's own model text read
  "Ranger General XP": the model check now reads the seller's title first and the AI's text only when the title
  names no model we know. Also "expedition" spelling, Razor High Lifter, mountain sleds, "foremen".
  **Seat count (the second hand audit, 4-seat box).** That same General XP then scored 90 at $13,000 against the
  4-seat going price of $19,000 - the ad never says 4 seats and $13,000 is the 2-seat price. Rule: a listing in a
  4-seat family whose title + description never say so is priced as the cheaper of the two models, is a comp for
  the 2-seat family (not the 4-seat one), stays in the 4-seat box, and the card / Telegram lead with "ad doesn't say
  4 seats - priced as the 2-seat model". First version caught 211 of 4,269 live - a read of all 211 found about
  half were real 4-seaters saying it in ways the pattern missed ("maxx", "Seats 6", "1000xp4", "Pioneer 1000-5D",
  "RZR Pro S 4", "turbo 4r", "Z10-4", "6 passengers", "NO TRADES 4 seater"), so it was NOT deployed like that.
  `categories.says_four` now covers those (+ "rear seats" / "back row" as weak signs that only keep the AI's
  reading), "Teryx 4x4" is no longer a Teryx4, and what the seller wants or bought ("looking to get into a 2
  seater") is not what they are selling. Final: ~120 live listings re-priced, nearly all Commander XT, General XP
  1000, Defender Limited / HD, Mule Pro-FX / FXR, Kawasaki Ridge, 2-seat Xpedition and non-Crew Rangers; 4-seat
  box 60+ went 144 -> 129; 26 listings changed group (18 CFMoto "XL" 6-seaters into the 4-seat group). Every real
  title from the audit is in the tests. Lesson: preview on a copy AND read the list before a rule like this ships.
  **Re-check queue.** Measured 35 min after the page-share fix went live: 4-seat box cards last confirmed a median
  10.6 h ago (20 of 27 past the 6 h target), UTV-fit trailer cards 37 h (all 13 past it), 232 shown cards due. The
  queue's first slots were going to listings the dashboard already hides as long unseen (two trailers unseen 25-30
  days): `shown_candidates` now skips those (`stale_candidates` has them).
  **Trailers too big (the hand audit, trailer box: all 13 cards at 60+).** The top card (80) was a 53 ft semi van
  ("2017 Utility VS2DK"), with a 26,000 lb air-brake equipment trailer (70) and a hay-wagon running gear (69)
  behind it: the UTV-fit check had a smallest size and no largest. `score.utv_fit` now returns "big" (not in the
  buy box, alerts or digest) over 30 ft, over 16,000 lb GVWR, or on unambiguous wording (semi trailer, dry van,
  reefer, kingpin, air brakes, hay / gravity wagon). 125 used trailers move out of "fits" (32-34 ft goosenecks,
  17-24k equipment trailers, semis). The first wording list was wrong and was caught by reading the preview:
  "semi" matched "semi-screwless siding" on 372 ordinary enclosed trailers and "running gear" matched dealer spec
  sheets.
  **One card per listing.** The same ad posted more than once (other site, repost, a dealer's duplicates) is one
  card with a "Posted N×" chip (`web.one_card_per_machine`: same title + price + year + length, and the other site
  or the same town - the alerts' rule; a copy Jon starred / staged / noted always stays). 1,149 of 26,016 cards
  fold away, 883 of them new dealer stock (one trailer SKU was up 16 times). Tests 90.

- 11/16 Find buy-box listings faster. Baseline (Facebook, private, posted in the 21 days to 11/16): 4-seat box n=66,
  found a median 0.8 h after posting, 75th pct 14.8 h, 90th 43 h (23 within 30 min); UTV-fit trailers n=99, median
  1.4 h, 75th 25 h, 90th 118 h. Causes: searches covered 100 mi while the boxes reach 150 (most late 4-seat finds
  were 100-150 mi out, found by the overnight sweep), and the fast lane ran 3 of 16 box searches. Now: each
  category searches as far as its buy box (`db.search_radius`, incl. the sweep); the fast lane runs every Polaris /
  Can-Am 4-seat search and every UTV-size trailer search, 10 per run, longest-waiting first (SEED_VERSION 7, new
  searches "ranger northstar", "general xp 4", "16 ft trailer", "18 ft trailer"); its budget share 45 -> 70 loads/h;
  ATVs and snowmobiles scanned daily (Setup). NorthStar / General misfiles added to resolve. Tests 90.
  **Re-measure ~11/23** with the same query (time from listed_at to first_seen, box listings, backlog = 0).

- 11/16 Checking layer after the AI (Jon: "this site shouldn't be so dumb with the brand and model and also the
  scoring"). Hand audit of the 220 best-scoring machines: brand nearly always right, ~1 in 12 materially wrong
  (family, category, fake price). `categories.resolve` now runs after every parse and once over the database
  (FAMILY_FIX_VERSION 4): model-name signatures (Polaris Predator / Fusion / x90 / Scrambler 50, Yamaha Bruin / Big
  Bear / Moto-4, Honda FourTrax / Recon, Ace, High Lifter, Trixx, Polaris Indy names in utility, snowmobile names
  in ATV ads), seat count (4-seat family -> 2-seat when the AI's seat count or the ad says 2-3 and nothing says
  MAX / Crew / 4 seats; title MAX / Crew / XP 4 -> 4-seat; trade wishes and Yamaha "R MAX 2" excluded), brand clash.
  New family "Maverick (2013-2018, pre-X3, 2-seat)". 765 listings changed (551 live). Measured first: silent
  "4-seat" ads the AI rates 4 seats price like 4-seaters (-2%), so those stay. Placeholder prices (1,234 / 12,345 /
  ...; 133 live) and auction ads score 35. Not changed: 40%+-under listings sell (24-27% in 14 days) and are removed
  no more often than fair ones (9-10%), so "too good to be true" stays a caution, not a penalty.
  `tests.RESOLVE_CASES` = 38 real titles from the audit + dry run; add every new misfile there. Tests 89.

- 11/15 (late) Brand clash: a "2023 Can am xt 700" was filed as a Honda Pioneer and shown as Great 81 (also already
  gone - it was in the new re-check queue, not reached yet, 17 min after that went live). `categories.fix_family`
  now drops the family when the title names a different brand than the family's (`family_brand` / `title_brands`):
  no typical price instead of a wrong one. 70 live listings, 2 of them 70+. FAMILY_FIX_VERSION 3. Tests 87.

- 11/15 Two Great cards Jon opened were dead (a 14-hour-old trailer removed, a 23-day-old ATV sold). 177 of 362 Great
  cards had not been confirmed in 3+ days: the old "hot" re-check took the 6 highest scores across all 43k
  listings per scan, after new listings had used the hourly budget (that ATV's page was last read 22 days ago).
  Now `scan.shown_candidates`: buy-box cards scoring 60+ are re-confirmed every 6 h and Great (75+) cards anywhere
  every 12 h, oldest confirmation first, 15 per full scan + 10 per night sweep run; they go ahead of the deep
  sweep's backlog in the page queue. "Confirmed" = a search showed it (searches carry sold / pending) or its page
  was read. Round-robin 6 -> 3, stale 4 -> 2, photo 6 -> 4 per scan to make room. Cards unconfirmed for a day
  say "last confirmed Nd ago". Queue on day one: 426 cards. Check in a few days how many Great cards are
  unconfirmed for 12 h+, and whether 40%+-under ("too good to be true?") listings vanish too fast to be worth
  showing near the top. Tests 87.

- 11/14 (late) Trailers: only ones that fit a 4-seat UTV (Jon: "if I buy a UTV I will also need a trailer").
  Alerts and the digest (incl. its price-cut section) no longer take a non-fitting trailer at any score - the
  "exceptional deal at 85+" exception is gone; the Trailers tab opens with "Fits a 4-seat UTV" ticked (untick for
  every size). Others are still scanned: they price the fitting ones. Title rule confirmed for Minnesota (Jon
  checked): no titles for ATVs / UTVs / sleds; trailers only over 4,000 lb gross - `flags.heavy_trailer` now uses
  the stated rating first, then tandem = over / single = under (a 16 ft single-axle was wrongly "big"). Wisconsin
  titles every trailer, but Jon registers in Minnesota. Tests 87.

- 11/14 Review build (Jon: "do them all"; ATVs to the digest; 4-seat = Polaris and Can-Am only).
  **Ranking.** (1) A deal that has sat fades: the part of the score above normal goes from full at 7-21 days listed
  to 40-60% at 45-90 days, per category (`score.AGE_FADE`); a 3%+ price cut restarts the clock (`listings.cut_at`,
  set by `scan.set_price`, backfilled once from price_history). (2) Red flags have levels (`app/flags.py`): a real
  problem keeps the old 15 points + cap at 70 + out of the comps; a small known issue costs no points - the typical
  price is lowered by what such listings actually ask in their category, learned each re-score
  (`score.issue_effects`; about 5% on a UTV, 13% on an ATV for one issue); "sold as-is" and missing features are
  ignored; no title is a problem only on a trailer big enough to be titled. (3) Instant alerts only for listings
  posted, or price-cut, in the last 7 days (Setup; `alert_max_age_days`). (4) Scorecard judges UTVs over 14 days.
  (5) 157 lawn tractors dropped from the zero-turns (`categories.is_lawn_tractor`).
  **Page.** Compact cards (photo, price, dollars + percent under typical, year / miles / town / days listed, caution
  chips; comps, offer, notes, Fix behind Details); "⏳ N days listed" chip; buy box in sections per category, trailers
  there only if they fit a UTV; sort and table column for dollars under typical; on a phone the photo sits left of
  the numbers (first card at ~330 px, was ~580; two-plus cards per screen) and filters fold behind one button.
  **Settings applied live:** ATV instant alerts off (digest on); utv4 models = the 15 Polaris / Can-Am families.
  Buy box on the day: 4-seat UTVs 186, trailers 164 (was 1,884 mixed). "Great" counts before -> after: mowers
  31 -> 8, trailers 36 -> 23, ATVs 62 -> 91 and sleds 126 -> 138 (small-issue listings no longer capped). Tests 87.

- 11/14 "Why $X?" and the Market tab had been failing since the 11/12 hardening ("disk I/O error"): with the
  system read-only the dashboard had no writable temp directory for SQLite's big sorts (the scan lanes had
  PrivateTmp, the dashboard did not). Fixed: `PRAGMA temp_store=MEMORY` in db.connect + PrivateTmp on every unit.
  Found while screenshotting the site for a review; nobody had opened either since. Tests 86.

- 11/14 ROOT CAUSE of the "Facebook blocked" pauses (walls.jsonl showed it): the control check had tried ZERO
  listings every time. Reading a page stamps a listing as just seen, so the most recently seen listings were always
  the batch itself, all skipped; "nothing to compare against" was then read as a block. A batch that merely ended
  on 3+ deleted listings paused Facebook for 2 h. The 11/06, 11/12 and 11/13 fixes all sat on top of this. Now
  the controls come from outside the batch (up to a day back) and "no control available" never pauses. The session
  renewal and 5-minute cool-off stay as safety nets. Still unknown whether a real item-page block ever happens:
  walls.jsonl will now show it with the controls it tried. Tests 85.

- 11/13 The 11/12 "walled session" theory was wrong: four more pauses overnight (15:19, 23:54, 03:23, 08:29) with
  session renewal in place. Each time the tail of an item-page batch and three known-live listings failed, yet an
  hour after the 08:29 pause a probe read 7 of 8 listings (the miss was a deleted one). Now: when the controls
  fail, wait 5 minutes, renew the session and test again; pause only if still unreadable (`COOL_OFF_SECS`). What the
  failing pages looked like is appended to /opt/deals/data/audit/walls.jsonl (final URL, title, size, login
  redirect) and the log gets a ". item pages unreadable ..." line. **Next step depends on that file**: if
  cool-offs recover, it is a short throttle and the page pace should drop; if not, the block is real. Tests 84.

- 11/12 15:17 Login-token check switched to blocking: Jon's real request verified, audience tag pinned
  (`CF_ACCESS_AUD` + `CF_ACCESS_VERIFY=enforce` in /opt/deals/.env; previous file kept as .env.bak-20261112).
  A request from the tunnel with only the e-mail header now gets 403. If the Access app is ever re-created in
  Cloudflare its tag changes: set `CF_ACCESS_VERIFY=log`, restart deals-web, read the new tag from the log.

- 11/12 14:27 second Facebook pause of the day, also not an address block: the last 8 item pages of an 85-page scan
  and three known-live listings all failed, yet a new browser read just-seen listings four minutes later (and the
  fast lane's searches never stopped). Working theory: Facebook walls a browser *session* after a long run of item
  pages. Now the session is renewed every 40 item pages, after 3 failures in a row, and before the control check
  (`Facebook.fresh`, `scan._renew`); only failures in a clean session pause Facebook. Watch the log for a few days:
  if pauses still happen it is something else. Tests 83.

- 11/12 Hardening + follow-ups. Every service runs as the unprivileged `deals` user (read-only system, writes only
  under /opt/deals/data, cannot read .env, Chromium sandbox on; browsers in /opt/deals/pw-browsers; installer sets
  it up and re-owns data on every deploy). **Manual commands on .82: `runuser -u deals -- ...`** (a root run can
  leave root-owned database files; the units re-own them at start). Cloudflare Access token verified in the gate
  (signature, issuer, expiry, e-mail; `CF_ACCESS_TEAM=systemgo`, log-only until the audience tag is pinned; needs
  PyJWT[crypto] in the venv - installed by hand, in requirements.txt). Nightly backup can run twice a day.
  4-seat UTV alert bar 75 -> 70: the week before had 0 at 75+ and 3 at 70-74, one of them (2022 RZR XP 4 Ultimate,
  $11,500 vs $15,705) already sold. Checked and left alone: database backups (whole container to PBS nightly at
  04:00 + live DB in the OneDrive offsite set); trailer weight-class guessing (made the affected trailers worse:
  middle-half spread 61 -> 70 pts) - and trailer discounts already predict sales (30%+ under sells 18.3% in 3 days
  vs 6.8% over typical), so trailer pricing stays as is. Tests 82.

- 11/12 False "Facebook blocked" pause 08:20-10:19 (the 11/06 fix did not cover it): a full scan's item-page batch
  had 28 of 52 pages fail, the single control page failed too, and Facebook was paused 2 h - while the fast lane's
  searches at 08:10 worked and everything loaded the moment the pause ended. Now a wall needs an unbroken run of
  3+ failures to the end of the batch (a page that loads after failures proves those were removals) AND three
  known-live listings failing (was one). Walled pages are no longer counted toward "removed". Tests 81.

- 11/11 21:21 outage ("database is locked", every scan lane crashing, ~15 min): clearing a buying stage wrote NULL
  into `starred` (NOT NULL), the request failed mid-write and the dashboard process kept SQLite's write lock until
  it was restarted. Fixed both: clearing a stage keeps the star, and every connection a dashboard request opens is
  rolled back and closed when the request ends, however it ends (`web.connect` + the gate middleware). Tests 81.

- 11/11 Scoring round 2 (Jon: "fix the others, get it production ready"). Reposts (same year + exact miles + town)
  count once at the latest price and never price themselves (~750 UTV/ATV comps removed). Defender Limited = cab +
  heat + A/C even when unstated, A/C implies a cab, Lone Star = top trim (Limited went from +20% to +2% vs typical).
  Sub-model matching extended to jet skis (engine class), mowers (series: Scag Liberty vs Cheetah, Bad Boy MZ vs
  Rogue...) and off-brand machines in the "Other" families. `categories.fix_family`: Maverick R families, Pro S 4,
  pre-2022 "Turbo" 4-seaters, families the model year rules out get no typical (one-off pass over old listings via
  `family_fix_version`). Trailers with no size in the ad get no typical. "Why $X?" shows lined-up values for
  trend-line comps. Re-score 28 s -> 20 s (`usage.doubt` patterns compiled once, comps as namedtuples).
  Checked and dropped: "typical from private sellers only" (dealer +1% vs private +2% for UTVs - no difference).
  Outcome check (2,661 fresh private listings): 15-25% under now sells 12.0% in 3 days (was 9.6%); the 65 listings
  that dropped out of "20%+ under" sold 3.1% (average 7.6%) - they were not deals. "Great" counts start of day ->
  now: utv4 30 -> 18, utv2 128 -> 84, ATV 133 -> 62, jet skis 47 -> 25, mowers 61 -> 32. Tests 80.

- 11/11 Scoring review (Jon: comps looked off on older models, miles, trims). Year and miles were fine on average;
  the cause was sub-models pooled in one family (Defender MAX HD9 -19% vs "typical", Ranger 1000 non-XP -14 to -20%,
  Sportsman 1000 +58%, Outlander 450 -16%), so most "Great" scores were just the cheaper version. Now UTV / ATV comps
  are narrowed to the same sub-model when 8+ exist (`app/variant.py`: engine class, Ranger 1000 XP vs non-XP,
  Defender HD number, diesel); a known sub-model with too few of its own is compared with the family, says so, and
  its score is pulled toward the middle. Trend-line estimates now count only same-age comps, so the thin-comp
  damping applies to them. Buy box before/after: 4-seat UTVs at the alert bar 4 -> 3, ATVs 29 -> 6. Tests 79.

- 11/11 Morning digest: starred listings that sold / were removed drop off the "Watching" list once their
  watch alert has gone out (they are not shown on the site, so the star could not be taken off).
- 11/06 Morning "Facebook blocked, pausing 2 h" alerts were false: every one came from the item-page wall check
  (searches in the same run worked). Deleted listings redirect to login exactly like a block, and the re-checks
  target long-unseen listings (live test: 6/6 long-unseen pages failed, 3/3 listings seen within the hour loaded).
  The check now loads one listing a search showed in the last 3 h before calling it a wall
  (`scan.control_readable`); if that loads, the failures are recorded as removals. 5 false pauses 11/01-11/06.

- 11/04 Enhancement round (Jon's picks): "🎯 My buy box" view is the default (instant-alert categories within their
  limits, same rules as alerts); per-category Scan speed in Setup (`scan_every`; daily = no fast lane, swept only at
  night) - mowers, jet skis, 2-seat UTVs, 3-wheelers set to daily; card buttons wrap on narrow screens; ranking
  tapers past 40% under ("too good to be true?" flag) and discounts no lower than the sold price count 30% less;
  digest "Price cuts into deal range"; opened listings fade + "Hide ones I've opened"; Compare shortlist table;
  Trip panel in Setup (POST/DELETE /api/trip, auto-return at the next scan after the date); Min $ and Max year
  filters; API errors show the server's reason.

- 11/04 Review of the recurring issues. Measured: top 30 dashboard listings 29 active + 1 pending (none deleted);
  random 30 shown 4-seat UTVs: 25 active, 2 pending, 3 deleted (10%). Fixes: page checks re-aimed at listings
  still shown but unseen 2+ days, instant-alert categories first (`fading_candidates`, 14/full scan + 10/night;
  long-hidden "stale" checks 12 -> 4). Photo saver bug: a SQL LIMIT over top scores filled with expired links so
  working links further down were never saved - now filters all candidates, 1,000/full scan. Facebook photo
  links die ~4.4 d after a sighting; the 4.5k photo-less shown cards were all last seen 5-8 d ago and will clear
  as they are re-seen or age out. Feedback poller: Telegram 5xx/timeouts no longer dump tracebacks (153 in the
  log, with the bot token in the URL - token redacted from all deals logs). Cards say "last confirmed up Nd ago".

- 11/03 Dashboard hides Facebook listings unseen by any search/sweep/page check for a sweep cycle (~8.6 d; 14.8k were
  unseen 7 d+ while page checks run ~1,600/day over 35.6k live) - records unchanged, page check still decides
  "ended". Craigslist gone after 3 days unseen (was the sweep-based 8.6 d).

- 11/03 Photos saved on our own disk (Facebook links expire in days; 16k of 30k had gone blank): images.py caches
  each photo while its link works (every full scan + one-off backfill), served at /img/...; item pages supply a
  fresh og:image; 6 top-scoring listings with expired photos get their page re-read per full scan (+10 at night).
  Slim feed: /api/listings carries only filter/table/map fields (13.1 -> 3.1 MB); cards fetch details for the
  ~120 on screen from /api/cards. Live listings 38.6k.

- 10/17 Offer notes load when the Offer box opens; dashboard hides listings past 250 mi (Setup "Show listings within",
  starred always shown; still used as comps). Feed 11.3 -> 8.75 MB. Trip mode for Appleton, WI: search area moved
  to Appleton (FB slug `appleton`; Craigslist followed via the ZIP), restored to Plymouth 10/18 06:00 as planned,
  one-off timer + files removed.

- 10/15 Best-deal order breaks score ties by comps (confidence), then distance, then newest (was newest only).

- 10/12 Per-category "Min $ saved" (buy box; blank = global $1,500): mowers/trailers/ATVs $500, PWC/sleds $750, trikes $300.
- 10/12 Check-in: score bonuses for price cut / below-sold / low use dropped (shown, no points; none predicted a
  3-day sale within its discount band) -> 75+ / 60-74 / 45-59 / <45 sell 18 / 15 / 12 / 11% in 3 days; Great 1,273 -> 708.
  Scorecard = fresh private listings, sold/pending within 3 days (was every listing incl. backlog, removals counted).
  Trim values learned per family (cap 30%); Commander XT no longer "lower trim". Per-category alert bar
  (buy box "Alert at score"): 4-seat UTVs 75, rest 80. Year trend re-checked: 7 of 323 modern adjacent years inverted.
  Reminder timer deleted.
- 10/12 Sold pull waits out the hourly Facebook budget (holding the lock, fast lane still first, 3 h cap)
  instead of quitting - on 10/12 the overnight sweep had spent the hour and the 04:30 pull got 0.
- 10/11 Facebook blocked at the 300/h cap (back-off worked) -> hourly budget 300 -> 220.
- 10/10 Telegram 👍/👎 + seller opener in alerts; feedback poller; TODO.md.
- 10/09 Why-this-price panel, Fix (corrections), buying stages, alert activity log; Codex round 3 (real rollback
  with release check + deploy tests, feed revision, Gone survives page checks, route-aware hand-offs).
- 10/09 Full code review (3 reviewers, 57 findings): page checks decide gone, hourly Facebook budget, price-cut
  re-alerts, title-only re-reads, trailer ceiling by axles, "$X each", dashboard perf, ~30 smaller fixes.
- 10/09 Fast lane gets its turn during long scans; listings feed gzipped/cached/304 (35 MB -> 6 MB, 0 B on refresh).
- 10/08 Buy box (per category: models, year, price, miles/hours, distance, instant vs digest); towns-not-counties
  geocoding; reposts merge; stricter red flags.
- 10/05 Deep sweep (price-band searches reach the older listings a Facebook search never shows); Codex rounds 1-2.
