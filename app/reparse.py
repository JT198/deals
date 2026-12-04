"""Re-run the LLM parse over existing listings (after a prompt change), then rescore.

  python -m app.reparse            # listings currently marked relevant
  python -m app.reparse --all      # everything not gone
  python -m app.reparse --flagged  # live listings with red flags (after a red-flag prompt change)
  python -m app.reparse --since 1796404020   # every listing first seen since that unix time (after a model change)
"""
import asyncio
import sys

import httpx

from . import db, parse, score


async def main(all_rows: bool, flagged: bool = False, since: int | None = None):
    con = db.connect()
    where, args = "status != 'gone'" + ("" if all_rows else " AND relevant = 1"), ()
    if flagged:
        where = "status IN ('active', 'pending') AND relevant = 1 AND COALESCE(red_flags, '[]') NOT IN ('[]', '')"
    if since is not None:      # relevant or not: the model that read them may have got that wrong too
        where, args = "status != 'gone' AND parsed = 1 AND first_seen >= ?", (since,)
    rows = con.execute(f"SELECT * FROM listings WHERE {where}", args).fetchall()
    changed = 0
    async with httpx.AsyncClient() as http:
        for r in rows:
            p = await parse.parse(http, dict(r))
            if p is None:
                continue
            changed += p["relevant"] != r["relevant"]
            cols = ", ".join(f"{k} = ?" for k in p)
            con.execute(f"UPDATE listings SET {cols}, parsed = 1, equipment = NULL WHERE id = ?", (*p.values(), r["id"]))
            db.apply_correction(con, r["id"])      # what Jon fixed by hand stays fixed (as in scan.parse_pending)
            con.commit()
    score.rescore_all(con)
    print(f"reparsed {len(rows)}, relevance flipped on {changed}")


if __name__ == "__main__":
    db.init()
    since = int(sys.argv[sys.argv.index("--since") + 1]) if "--since" in sys.argv else None
    asyncio.run(main("--all" in sys.argv, "--flagged" in sys.argv, since))
