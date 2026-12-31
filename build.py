#!/usr/bin/env python3
"""Fetch EuroLeague box scores, compute fantasy stats, write site/data.json.
Standard library only. Usage: python build.py [--force]"""
import json, math, sys, time, urllib.request
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

SEASON = "E2026"
API = f"https://api-live.euroleague.net/v2/competitions/E/seasons/{SEASON}"
ROOT = Path(__file__).parent
BOX, POSF, OUT = ROOT/"data/box.json", ROOT/"data/positions.json", ROOT/"site/data.json"
PRICEF = ROOT/"data/prices.json"
POS = "GFC"
# Price rule fitted on this season's real changes (223 of 224 Round 20 changes exact):
# change = SLOPE * (fantasy points - PAR * price), to 0.1; -0.1 for not playing; never below 4.0
SLOPE, PAR, FLOOR = 0.04, 1.09, 4.0
MIN_GAMES = 5        # games before a player's numbers are used to fit the projection
SHRINK = 4           # games of "league average" blended into each player's average


def get(url, tries=4):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "euroleague-fantasy-page/1.0"})
            with urllib.request.urlopen(req, timeout=40) as r:
                return json.load(r)
        except Exception as e:
            if i == tries-1:
                raise RuntimeError(f"could not fetch {url}: {e}")
            time.sleep(3*(i+1))


def mean(x, d=0.0):
    x = list(x)
    return sum(x)/len(x) if x else d


def fetch(force):
    games = get(f"{API}/games?limit=500")["data"]
    if not games:
        raise RuntimeError("schedule came back empty")
    box = json.loads(BOX.read_text()) if BOX.exists() else {}
    names = box.setdefault("players", {})
    store = box.setdefault("games", {})
    coaches = box.setdefault("coaches", {})   # club -> [date of game, name]
    recent = datetime.now(timezone.utc) - timedelta(days=3)
    changed = 0
    # the last game of each club also tells who coaches it now
    lastg = {}
    for g in sorted((g for g in games if g["played"]), key=lambda g: g["utcDate"]):
        for k in ("local", "road"):
            lastg[g[k]["club"]["tvCode"]] = str(g["gameCode"])
    latest = {}
    for g in games:
        a, b, c = g["local"]["club"]["tvCode"], g["road"]["club"]["tvCode"], str(g["gameCode"])
        latest.setdefault((a, b), None)
        if c in (lastg.get(a), lastg.get(b)):
            latest[a, b] = c
    for g in games:
        c = str(g["gameCode"])
        if not g["played"]:
            continue
        when = datetime.fromisoformat(g["utcDate"].replace("Z", "+00:00"))
        # recent games are read again because the league corrects box scores
        need = any(coaches.get(g[k]["club"]["tvCode"], [""])[0] < g["utcDate"] for k in ("local", "road"))
        if c in store and not force and when < recent and not (need and latest[g["local"]["club"]["tvCode"], g["road"]["club"]["tvCode"]] == c):
            continue
        s = get(f"{API}/games/{c}/stats")
        rec = {}
        ok = True
        for k in ("local", "road"):
            rows, pts = [], 0
            who, club = (s[k].get("coach") or {}).get("name"), g[k]["club"]["tvCode"]
            if who and coaches.get(club, [""])[0] <= g["utcDate"]:
                coaches[club] = [g["utcDate"], who]
            for p in s[k]["players"]:
                pl, st = p["player"], p["stats"]
                code = pl["person"]["code"]
                names[code] = [pl["person"]["name"], (pl.get("positionName") or "F")[0]]
                pts += st["points"] or 0
                rows.append([code, round((st["timePlayed"] or 0)/60, 1), int(st["valuation"] or 0)])
            # a finished game's player points must add up to the score
            ok &= bool(rows) and pts == g[k]["score"]
            rec[k] = rows
        if not ok:
            print(f"game {c}: box score incomplete, will retry next run")
            continue
        if store.get(c) != rec:
            store[c] = rec
            changed += 1
        time.sleep(0.15)
    return games, box, changed


def solve(X, y, ridge=1e-6):
    n = len(X[0])
    A = [[sum(r[i]*r[j] for r in X)+(ridge if i == j else 0) for j in range(n)] + [sum(r[i]*t for r, t in zip(X, y))] for i in range(n)]
    for i in range(n):
        p = max(range(i, n), key=lambda r: abs(A[r][i])); A[i], A[p] = A[p], A[i]
        for r in range(n):
            if r != i:
                f = A[r][i]/A[i][i]
                A[r] = [a-f*b for a, b in zip(A[r], A[i])]
    return [A[i][n]/A[i][i] for i in range(n)]


def fantasy(r):
    """PIR plus 10% of its size in a win (so -5 in a win is -4.5)."""
    return r["pir"]+(0.1*abs(r["pir"]) if r["win"] else 0)


def price_change(price, points):
    return math.floor(SLOPE*(points-PAR*price)*10+0.5+1e-9)/10


def roll_prices(prices, games, rows, roster):
    """Apply every fully played round that is not in the price file yet. Returns True if anything changed."""
    changed = False
    while True:
        rd = prices["through"]+1
        gs = [g for g in games if g["round"] == rd]
        if not gs or not all(g["played"] for g in gs):
            return changed
        here = [r for r in rows if r["rd"] == rd]
        if len({r["game"] for r in here}) < len(gs):   # a box score is still missing
            return changed
        played, clubs = defaultdict(float), {g[k]["club"]["tvCode"] for g in gs for k in ("local", "road")}
        for r in here:
            if r["min"] > 0:
                played[r["code"]] += fantasy(r)
        team = {r["code"]: r["team"] for r in rows if r["rd"] <= rd}
        team.update(roster)
        prices["chg"] = {}
        for c, old in prices["p"].items():
            if c in played:
                new = old+price_change(old, played[c])
            elif team.get(c) in clubs:
                new = old-0.1
            else:
                continue
            new = max(FLOOR, round(new, 1))
            prices["chg"][c] = round(new-old, 1)
            prices["p"][c] = new
        prices["through"] = rd
        changed = True


def coach_points(margin, overtime=False):
    a = abs(margin)
    if margin > 0:
        return 10 if overtime or a <= 10 else 20 if a <= 20 else 25
    return -5 if overtime or a <= 10 else -10 if a <= 20 else -20


class Model:
    """Everything known before round `rd` (exclusive)."""
    def __init__(self, rows, results, rd):
        self.h = [r for r in rows if r["rd"] < rd]
        self.by = defaultdict(list)
        for r in self.h:
            if r["min"] > 0:
                self.by[r["code"]].append(r)
        played = [r for r in self.h if r["min"] > 0]
        lg = {p: mean([r["pir"] for r in played if r["pos"] == p], 8.0) for p in POS}
        self.avg, self.sh, self.l5 = {}, {}, {}
        for c, rs in self.by.items():
            v = [r["pir"] for r in rs]
            self.avg[c] = mean(v); self.l5[c] = mean(v[-5:])
            self.sh[c] = (sum(v)+SHRINK*lg[rs[-1]["pos"]])/(len(v)+SHRINK)
        # overall opponent rating: how far players beat their own average (other games) against this team
        res = defaultdict(list)
        for c, rs in self.by.items():
            if len(rs) >= 3:
                t = sum(r["pir"] for r in rs)
                for r in rs:
                    res[r["opp"]].append(r["pir"]-(t-r["pir"])/(len(rs)-1))
        self.opp = {k: mean(v) for k, v in res.items()}
        mar = defaultdict(list)
        for g in results:
            if g["rd"] < rd:
                mar[g["home"]].append(g["m"]); mar[g["away"]].append(-g["m"])
        self.mar = {k: sum(v)/(len(v)+4) for k, v in mar.items()}

    def x(self, code, opp, home):
        return [1.0, self.sh[code], self.l5[code], self.opp.get(opp, 0.0), 1.0 if home else 0.0]

    def edge(self, team, opp, home):
        return self.mar.get(team, 0)-self.mar.get(opp, 0)+(3 if home else -3)

    def coach(self, team, opp, home):
        """Expected coach points: every possible final margin, weighted by how likely it is."""
        d = self.edge(team, opp, home)
        cdf = lambda x: 0.5*(1+math.erf((x-d)/13/math.sqrt(2)))
        return sum(coach_points(k)*(cdf(k+.5)-cdf(k-.5)) for k in range(-70, 71) if k)

    def win(self, team, opp, home):
        d = self.edge(team, opp, home)
        return 0.5*(1+math.erf(d/13/math.sqrt(2)))


def train(rows, results, upto):
    X, y = [], []
    for rd in range(6, upto):
        m = Model(rows, results, rd)
        for r in rows:
            if r["rd"] == rd and r["min"] > 0 and len(m.by.get(r["code"], [])) >= MIN_GAMES:
                X.append(m.x(r["code"], r["opp"], r["home"])); y.append(r["pir"])
    return solve(X, y, 1.0) if len(X) > 200 else [0, 1, 0, 0, 0]


def predict(m, w, code, team, opp, home):
    pir = sum(a*b for a, b in zip(w, m.x(code, opp, home)))
    p = m.win(team, opp, home)
    return pir, p, pir*(1+0.1*p)


def prepare(games, box, pos):
    rows, results = [], []
    for g in games:
        c = str(g["gameCode"])
        if c not in box["games"]:
            continue
        t = {k: g[k]["club"]["tvCode"] for k in ("local", "road")}
        m = g["local"]["score"]-g["road"]["score"]
        results.append(dict(rd=g["round"], home=t["local"], away=t["road"], m=m, code=c, date=g["utcDate"]))
        for k, o in (("local", "road"), ("road", "local")):
            for code, mn, pir in box["games"][c][k]:
                rows.append(dict(rd=g["round"], date=g["utcDate"], game=c, team=t[k], opp=t[o], home=k == "local",
                                 win=(m > 0) == (k == "local"), code=code, min=mn, pir=pir,
                                 pos=pos.get(code) or box["players"][code][1]))
    rows.sort(key=lambda r: r["date"]); results.sort(key=lambda r: r["date"])
    return rows, results


def nice(n):
    last, _, first = n.partition(", ")
    s = f"{first} {last}".strip().title()
    for a, b in ((" Iii", " III"), (" Ii", " II"), (" Iv", " IV"), ("Mc", "Mc")):
        s = s.replace(a, b)
    return " ".join("Mc"+w[2:].capitalize() if w.startswith("Mc") and len(w) > 3 else w.upper() if len(w) == 2 and w.lower() in ("aj","tj","pj","dj","rj","cj","jd") else w for w in s.split())


def dvp(rows, games_per_team=None):
    byteam = defaultdict(dict)
    for r in rows:
        byteam[r["opp"]].setdefault(r["game"], []).append(r)
    out = {}
    for t, gs in byteam.items():
        keep = list(gs.values())
        keep.sort(key=lambda x: x[0]["date"])
        if games_per_team:
            keep = keep[-games_per_team:]
        out[t] = {p: round(sum(r["pir"] for g in keep for r in g if r["pos"] == p)/len(keep), 1) for p in POS}
    return out


def compute(games, box, pos, roster, prices=None):
    rows, results = prepare(games, box, pos)
    todo = sorted((g for g in games if not g["played"]), key=lambda g: g["utcDate"])
    done = len(results)
    if done < sum(1 for g in games if g["played"])*0.98:
        raise RuntimeError("too many box scores missing; keeping the previous page")
    nxt = todo[0]["round"] if todo else max(r["rd"] for r in rows)  # by date, so a postponed old game cannot hold the page back
    m = Model(rows, results, 99)
    w = train(rows, results, max(r["rd"] for r in rows)+1)
    clubs = {g[k]["club"]["tvCode"]: g[k]["club"]["abbreviatedName"] for g in games for k in ("local", "road")}

    # who each club used last time out, and where each player is now
    last = {}
    for r in results:
        last[r["home"]] = last[r["away"]] = r["code"]
    sched = defaultdict(list)
    for g in todo:
        a, b = g["local"]["club"]["tvCode"], g["road"]["club"]["tvCode"]
        sched[a].append([b, 1, g["round"], g["utcDate"], g["date"][:10]]); sched[b].append([a, 0, g["round"], g["utcDate"], g["date"][:10]])

    turns = sorted({g["date"][:10] for g in todo if g["round"] == nxt})
    # turns already finished this round count too, so T2 stays T2
    all_turns = sorted({g["date"][:10] for g in games if g["round"] == nxt})
    # which game day (turn) each club plays on, this round and the next one
    order = []
    for g in todo:
        if g["round"] not in order:
            order.append(g["round"])
    order = order[:1]+[x for x in order[1:] if x > nxt][:1]
    plan = []
    for rd in order:
        gs = [g for g in games if g["round"] == rd]
        ds = sorted({g["date"][:10] for g in gs})
        plan.append(dict(r=rd, days=ds, games=[sum(g["date"][:10] == x for g in gs) for x in ds],
                         t={g[k]["club"]["tvCode"]: ds.index(g["date"][:10])+1 for g in gs for k in ("local", "road")}))
    # clubs that already played this round, with each player's real fantasy points
    turn_of = {str(g["gameCode"]): all_turns.index(g["date"][:10])+1 for g in games if g["round"] == nxt}
    done_turn = {t: turn_of[r["code"]] for r in results if r["rd"] == nxt for t in (r["home"], r["away"])}
    actual = {(r["code"], r["team"]): fantasy(r) for r in rows if r["rd"] == nxt and r["min"] > 0}
    players = []
    for code, rs in m.by.items():
        if len(rs) < 3:
            continue
        team = roster.get(code) or (rs[-1]["team"] if not roster else None)
        if not team:
            continue
        ingame = any(r["min"] > 0 for r in rs if r["game"] == last.get(team))
        mins = [r["min"] for r in rs]
        d = dict(id=code, n=nice(box["players"][code][0]), t=team, p=rs[-1]["pos"], gp=len(rs),
                 avg=round(m.avg[code], 1), l5=round(m.l5[code], 1),
                 fp=round(mean(fantasy(r) for r in rs), 1),
                 min=round(mean(mins), 1), m3=round(mean(mins[-3:]), 1), out=0 if ingame else 1,
                 h=round(mean((r["pir"] for r in rs if r["home"]), 0), 1), a=round(mean((r["pir"] for r in rs if not r["home"]), 0), 1),
                 log=[r["pir"] for r in rs[-5:]])
        nx = next((s for s in sched[team] if s[2] == nxt), None)
        if nx:
            pir, p, fp = predict(m, w, code, team, nx[0], nx[1])
            d.update(o=nx[0], hm=nx[1], x=round(fp, 1), wp=round(p*100), turn=all_turns.index(nx[4])+1)
        elif team in done_turn:
            d.update(turn=done_turn[team], done=1, pts=round(actual.get((code, team), 0), 1))
        later = next((s for s in sched[team] if len(plan) > 1 and s[2] == plan[1]["r"]), None)
        if later:
            d["xn"] = round(predict(m, w, code, team, later[0], later[1])[2], 1)
        ahead = [predict(m, w, code, team, s[0], s[1])[2] for s in sched[team][:3]]
        if ahead:
            d["x3"] = round(mean(ahead), 1)
        pr = (prices or {}).get("p", {}).get(code)
        if pr is not None:
            d.update(pr=pr, ch=prices["chg"].get(code, 0))
            if pr > FLOOR:
                d["be"] = round(math.ceil((PAR*pr-0.05/SLOPE)*10-1e-6)/10, 1)
            if "x" in d:
                d["gx"] = round(max(FLOOR, pr+price_change(pr, d["x"]))-pr, 1)
        players.append(d)
    players.sort(key=lambda d: -d.get("x", 0))

    ot = {str(g["gameCode"]) for g in games if any((g[k].get("partials") or {}).get("extraPeriods") for k in ("local", "road"))}
    cp = defaultdict(list)
    for r in results:
        for t, mg in ((r["home"], r["m"]), (r["away"], -r["m"])):
            cp[t].append((r["rd"], coach_points(mg, r["code"] in ot)))
    coaches = {}
    for t in clubs:
        c = dict(n=nice(box.get("coaches", {}).get(t, ["", clubs[t]])[1]), avg=round(mean(x for _, x in cp[t]), 1))
        nx = next((s for s in sched[t] if s[2] == nxt), None)
        if nx:
            c.update(x=round(m.coach(t, nx[0], nx[1]), 1), o=nx[0], hm=nx[1], turn=all_turns.index(nx[4])+1)
        elif t in done_turn:
            c.update(done=1, turn=done_turn[t], pts=next(x for rd, x in cp[t] if rd == nxt))
        later = next((s for s in sched[t] if len(plan) > 1 and s[2] == plan[1]["r"]), None)
        if later:
            c.update(xn=round(m.coach(t, later[0], later[1]), 1), on=later[0], hn=later[1])
        ahead = [m.coach(t, s[0], s[1]) for s in sched[t][:3]]
        if ahead:
            c["x3"] = round(mean(ahead), 1)
        coaches[t] = c
    season, l5 = dvp(rows), dvp(rows, 5)
    ov = {t: round(m.opp.get(t, 0), 1) for t in clubs}
    data = dict(
        round=nxt, through=max(r["rd"] for r in rows), games=done, clubs=clubs, dvp=season, dvp5=l5, overall=ov,
        lastgame=results[-1]["date"],
        fixtures=[dict(r=g["round"], h=g["local"]["club"]["tvCode"], a=g["road"]["club"]["tvCode"], d=g["utcDate"],
                       turn=all_turns.index(g["date"][:10])+1, hw=round(100*m.win(g["local"]["club"]["tvCode"], g["road"]["club"]["tvCode"], True)))
                  for g in todo if g["round"] == nxt],
        next={t: [[o, h, r] for o, h, r, _, _ in s[:5]] for t, s in sched.items()},
        plan=plan, coaches=coaches, turns=[all_turns.index(t)+1 for t in turns], players=players, unlabelled=sorted({box["players"][r["code"]][0] for r in rows if r["code"] not in pos and r["min"] > 0}))
    return data


def main(force=False):
    games, box, changed = fetch(force)
    pos = json.loads(POSF.read_text())
    try:
        roster = {p["person"]["code"]: p["club"]["tvCode"] for p in get(f"{API}/people?personType=J&limit=1500")["data"] if p.get("active")}
    except Exception as e:
        print("roster unavailable, using last box scores:", e); roster = {}
    prices = json.loads(PRICEF.read_text())
    if roll_prices(prices, games, prepare(games, box, pos)[0], roster):
        PRICEF.write_text(json.dumps(prices, indent=0, sort_keys=True))
    data = compute(games, box, pos, roster, prices)
    data["pricesThrough"] = prices["through"]
    old = json.loads(OUT.read_text()) if OUT.exists() else {}
    same = {k: v for k, v in old.items() if k != "built"} == json.loads(json.dumps(data))
    if same:
        print("nothing new"); return
    data["built"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    OUT.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")))
    BOX.write_text(json.dumps(box, ensure_ascii=False, separators=(",", ":"), sort_keys=True))
    print(f"updated: {data['games']} games, {changed} new or corrected, next round {data['round']}")


if __name__ == "__main__":
    main("--force" in sys.argv)
