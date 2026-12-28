# EuroLeague Fantasy Matchups

A page with defence versus position, a captain planner, the next five opponents and player form for EuroLeague fantasy. It updates itself after games.

## Setup

1. In **Settings → Pages**, set **Source** to **GitHub Actions**.
2. In **Actions → Update stats**, press **Run workflow**.

After that a scheduled job checks for finished games every 30 minutes in the evening, and three more times a day. GitHub can start scheduled jobs late.

## Files

- `build.py` downloads new box scores, recalculates everything and writes `site/data.json`. It needs only Python.
- `data/positions.json` holds the fantasy game's position (G, F or C) for each player code. Players not listed use their official EuroLeague position. Add new signings here.
- `site/index.html` is the page.

If a box score is incomplete or the EuroLeague feed is down, the job keeps the previous numbers and tries again next time.

## Next season

Change `SEASON` in `build.py`, delete `data/box.json`, and update `data/positions.json`.
