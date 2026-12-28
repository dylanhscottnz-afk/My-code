"""Historical 2025/26 FPL replay. Requires verified deadline snapshots and results.
No synthetic match results. See archive schema in load_archive().
"""
import json
from pathlib import Path
import math
import random
from copy import deepcopy
from collections import Counter

PLAYER_COUNT = 891
SQUAD_SIZE = 15
PLAYER_INPUTS = 25
SLOT_OUTPUTS = PLAYER_COUNT + 5
INPUT_COUNT = PLAYER_COUNT * PLAYER_INPUTS + 7
OUTPUT_COUNT = SQUAD_SIZE * SLOT_OUTPUTS + 5
CHIPS = ("None", "BenchBoost", "Wildcard", "FreeHit", "TripleCaptain")
POSITION_COUNTS = (2, 5, 5, 3)
GLOBAL_KEYS = ("Money", "FreeTransfers", "Gameweek", "Wildcard",
               "FreeHit", "TripleCaptain", "BenchBoost")
# Official FPL average_entry_score from the checked 2025/26 season snapshot.
# https://raw.githubusercontent.com/Randdalf/fplcache/main/cache/2026/5/25/1951.json.xz
GAMEWEEK_AVERAGES = (
    54, 51, 48, 63, 42, 46, 60, 56, 46, 65,
    38, 39, 35, 58, 49, 60, 66, 44, 40, 42,
    48, 40, 44, 55, 58, 58, 45, 53, 54, 43,
    38, 46, 66, 36, 50, 65, 53, 41,
)
_STATE = None


def load_archive(path):
    """JSON: {"season":"2025-26", "weeks": {"1": {"Players": {"0":
    { ... original Data_Table player fields ... }, ...}, "Results": {"0":
    {"Points": 2, "Minutes": 90}, ...}}, ... through "38"}}.
    Player IDs must be stable across all weeks. Players must be deadline
    snapshots, not post-match data. Results are final gameweek totals.
    """
    with open(path, encoding="utf-8") as f:
        archive = json.load(f)
    if archive.get("season") != "2025-26":
        raise ValueError("Expected historical season 2025-26")
    weeks = archive["weeks"]
    ids = {str(i) for i in range(PLAYER_COUNT)}
    for w in range(1, 39):
        week = weeks[str(w)]
        if set(week["Players"]) != ids or set(week["Results"]) != ids:
            raise ValueError(f"Gameweek {w}: expected {PLAYER_COUNT} stable player IDs")
        for i in ids:
            row = week["Players"][i]
            if not 0 <= int(row["Position"]) < 4 or not 0 <= int(row["Club"]) < 20:
                raise ValueError(f"Invalid position or club: GW{w}, player {i}")
            result = week["Results"][i]
            int(result["Points"]); int(result["Minutes"])
    return weeks


class Season:
    def __init__(self, seed=None, roster=None, archive_path=None):
        if roster is not None:
            raise ValueError("Historical replay uses the archived roster, not a custom roster")
        self.archive = load_archive(archive_path or Path(__file__).with_name("FPL_2025_26.json"))
        self.rng = random.Random(0 if seed is None else seed)
        self.week = 1
        self.total = 0
        self.last_result = None
        self.history = []
        self.chips = {c: 1 for c in CHIPS[1:]}
        self.free = 1
        self.bank = 1000
        self.players = []
        self._prepare_week()
        self.squad = self._initial_squad()
        self.purchase = {i: self.players[i]["price"] for i in self.squad}
        self.bank -= sum(self.purchase.values())

    def _initial_squad(self):
        squad = []
        counts = Counter()
        budget = self.bank
        remaining = 15
        for pos, amount in enumerate(POSITION_COUNTS):
            for _ in range(amount):
                allowed = [i for i, p in enumerate(self.players)
                           if p["pos"] == pos and i not in squad
                           and p["available"] and p["price"] > 0 and counts[p["club"]] < 3]
                allowed.sort(key=lambda i: self.players[i]["price"])
                affordable = [i for i in allowed if self.players[i]["price"] <= budget/remaining]
                if not affordable:
                    raise ValueError("Could not construct a starting squad within the budget.")
                shortlist = affordable[:max(1, len(affordable)*2//3)]
                pid = self.rng.choice(shortlist)
                squad.append(pid)
                counts[self.players[pid]["club"]] += 1
                budget -= self.players[pid]["price"]
                remaining -= 1
        return sorted(squad)

    def _prepare_week(self):
        self.rows = self.archive[str(self.week)]["Players"]
        self.players = [dict(name=r["Name"], club=int(r["Club"]),
                             pos=int(r["Position"]), price=round(float(r["Price"])*10),
                             available=bool(r["Available"]))
                        for r in (self.rows[str(i)] for i in range(PLAYER_COUNT))]

    def _selling(self, pid):
        price = self.players[pid]["price"]
        paid = self.purchase[pid]
        return price if price <= paid else paid + (price-paid)//2

    def snapshot(self):
        data = deepcopy(self.rows)
        owned = set(self.squad)
        for i in range(PLAYER_COUNT):
            row = data[str(i)]
            row["InMyTeam"] = int(i in owned)
            row["SellingPrice"] = self._selling(i)/10 if i in owned else 0
        return {"Global": {"Money": self.bank/10, "FreeTransfers": self.free,
                           "Gameweek": self.week, **self.chips}, "Players": data}

    def _decode(self, output):
        if len(output) != OUTPUT_COUNT:
            raise ValueError(f"Expected {OUTPUT_COUNT} outputs, got {len(output)}.")
        output = [float(x) for x in output]
        if not all(math.isfinite(x) for x in output):
            raise ValueError("Outputs must all be finite numbers.")
        slots = [output[i*SLOT_OUTPUTS:(i+1)*SLOT_OUTPUTS] for i in range(15)]
        chip_scores = output[15*SLOT_OUTPUTS:]
        chip = max((c for c in CHIPS if c == "None" or self.chips[c]),
                   key=lambda c: chip_scores[CHIPS.index(c)])
        return slots, chip

    def _transfer(self, slots, chip):
        old = sorted(self.squad)
        old_set = set(old)
        new = old[:]
        changes = {}
        counts = Counter(self.players[i]["club"] for i in old)
        # Raw transfer logit > 0 means yes. Highest priority requests first.
        for slot in sorted(range(15), key=lambda i: slots[i][0], reverse=True):
            if slots[slot][0] <= 0:
                continue
            sell = old[slot]
            player = self.players[sell]
            cash = self.bank + self._selling(sell)
            candidates = (i for i,p in enumerate(self.players)
                          if p["pos"] == player["pos"] and i not in old_set
                          and i not in new and p["available"] and 0 < p["price"] <= cash
                          and counts[p["club"]] - int(p["club"] == player["club"]) < 3)
            buy = max(candidates, key=lambda i: slots[slot][1+i], default=None)
            if buy is None:
                continue
            self.bank = cash-self.players[buy]["price"]
            counts[player["club"]] -= 1
            counts[self.players[buy]["club"]] += 1
            del self.purchase[sell]
            self.purchase[buy] = self.players[buy]["price"]
            new[slot] = buy
            changes[sell] = buy
        self.squad = new
        return old, new, changes

    def _lineup(self, squad, slots):
        # Each original slot's role logits apply to its replacement, if any.
        scores = {pid: slots[i][PLAYER_COUNT+1:SLOT_OUTPUTS] for i,pid in enumerate(squad)}
        ranked = {pos: sorted((i for i in squad if self.players[i]["pos"] == pos),
                              key=lambda i: -scores[i][2], reverse=True)
                  for pos in range(4)}
        best, best_score = None, -math.inf
        for d in range(3,6):
            for m in range(2,6):
                f = 10-d-m
                if not 1 <= f <= 3:
                    continue
                lineup = ranked[0][:1]+ranked[1][:d]+ranked[2][:m]+ranked[3][:f]
                value = sum(-scores[i][2] for i in lineup)
                if value > best_score:
                    best, best_score = lineup, value
        captain = max(best, key=lambda i: scores[i][0])
        vice = max((i for i in best if i != captain), key=lambda i: scores[i][1])
        bench = sorted((i for i in squad if i not in best and self.players[i]["pos"] != 0),
                       key=lambda i: scores[i][3], reverse=True)
        bench_gk = next(i for i in squad if i not in best and self.players[i]["pos"] == 0)
        return best, captain, vice, bench, bench_gk

    def _play_matches(self):
        results = self.archive[str(self.week)]["Results"]
        return ([int(results[str(i)]["Points"]) for i in range(PLAYER_COUNT)],
                [int(results[str(i)]["Minutes"]) for i in range(PLAYER_COUNT)])

    def _score(self, lineup, captain, vice, bench, bench_gk, chip, points, minutes):
        final = list(lineup)
        auto = []
        if chip != "BenchBoost":
            missing_gk = next((i for i in final if self.players[i]["pos"]==0 and not minutes[i]), None)
            if missing_gk is not None and minutes[bench_gk]:
                final[final.index(missing_gk)] = bench_gk
                auto.append((missing_gk,bench_gk))
            for sub in bench:
                if not minutes[sub]:
                    continue
                for out in final[:]:
                    if minutes[out] or self.players[out]["pos"]==0:
                        continue
                    test = [sub if i==out else i for i in final]
                    c = Counter(self.players[i]["pos"] for i in test)
                    if c[0]==1 and 3<=c[1]<=5 and 2<=c[2]<=5 and 1<=c[3]<=3:
                        final = test
                        auto.append((out,sub))
                        break
        counting = final if chip != "BenchBoost" else final+bench+[bench_gk]
        actual_captain = captain if minutes[captain] else vice if minutes[vice] else None
        score = sum(points[i] for i in counting)
        if actual_captain is not None:
            score += points[actual_captain]*(2 if chip=="TripleCaptain" else 1)
        return score, auto, actual_captain

    def step(self, output, print_result=False):
        if self.week>38:
            raise RuntimeError("Season complete. Call Start_Season() to start again.")
        slots, chip = self._decode(output)
        saved = (self.squad[:], self.purchase.copy(), self.bank)
        old, new, changes = self._transfer(slots, chip)
        count = len(changes)
        extra_transfers = 0 if chip in ("Wildcard","FreeHit") else max(0,count-self.free)
        hits = 4 * extra_transfers
        if chip != "None":
            self.chips[chip] = 0
        lineup, captain, vice, bench, bench_gk = self._lineup(new, slots)
        points, minutes = self._play_matches()
        gross, auto, actual_captain = self._score(lineup,captain,vice,bench,bench_gk,chip,points,minutes)
        reward = gross-hits
        average = GAMEWEEK_AVERAGES[self.week - 1]
        error = average - reward
        self.total += reward
        roles = {i:"Starter" for i in lineup}
        roles.update({i:f"Sub {n+1}" for n,i in enumerate(bench)})
        roles[bench_gk] = "Reserve GK"
        roles[captain] = "Triple Captain" if chip=="TripleCaptain" else "Captain"
        roles[vice] = "Vice-captain"
        self.last_result = {
            "Gameweek":self.week, "Players":[
                {"PlayerID":before,"Name":self.players[before]["name"],
                 "Transfer":before in changes, "ReplacementID":after if before!=after else None,
                 "Replacement":self.players[after]["name"] if before!=after else None,
                 "Role":roles[after], "Points":points[after]}
                for before,after in zip(old,new)],
            "Chips":{c:c==chip for c in CHIPS[1:]},
            "Captain":self.players[captain]["name"],
            "ViceCaptain":self.players[vice]["name"],
            "ActualCaptain":self.players[actual_captain]["name"] if actual_captain is not None else None,
            "AutoSubs":[(self.players[a]["name"],self.players[b]["name"]) for a,b in auto],
            "GrossPoints":gross,"ExtraTransfers":extra_transfers,"TransferPenalty":hits,
            "Reward":reward,"AveragePoints":average,"Error":error,"SeasonPoints":self.total}
        self.history.append(self.last_result)
        if chip=="FreeHit":
            self.squad,self.purchase,self.bank = saved
        if chip in ("Wildcard","FreeHit"):
            self.free = self.free
        else:
            self.free = min(5,max(0,self.free-count)+1)
        self.squad.sort()
        self.week += 1
        if self.week == 20:
            self.chips = {c: 1 for c in CHIPS[1:]}
        if self.week <= 38:
            self._prepare_week()
        if print_result:
            Print_Last_Result(self.last_result)
        return self.snapshot(), reward, self.week>38, average


def Get_Inputs(Data_Table, Normalize=True):
    """Flatten all player rows in ID order, then the 7 global inputs."""
    players = Data_Table["Players"]
    result = []
    for i in range(PLAYER_COUNT):
        p = players[str(i)] if str(i) in players else players[i]
        values = [p["InMyTeam"],p["Price"],p["Position"],*p["Last5Points"]]
        for o,r in zip(p["Next3Opponents"],p["OpponentPositions"]):
            values.extend((o,r))
        values.extend((p["Club"],p["ClubForm"],p["Available"],p["Starter"],
                       *p["HomeAway"],p["ClubPosition"],p["AverageMinutes"],
                       p["PointsPerGame"],p["SellingPrice"]))
        scales = [1,15.5,3,20,20,20,20,20,19,20,19,20,19,20,19,1,1,1,1,1,1,20,90,20,15.5]
        if len(values)!=25:
            raise ValueError(f"Player {i} does not have exactly 25 inputs.")
        result.extend(float(v)/s if Normalize else float(v) for v,s in zip(values,scales))
    g = Data_Table["Global"]
    scales = (100,5,38,1,1,1,1)
    result.extend(float(g[k])/s if Normalize else float(g[k]) for k,s in zip(GLOBAL_KEYS,scales))
    assert len(result)==INPUT_COUNT
    return result


def _season():
    if _STATE is None:
        raise RuntimeError("Call Start_Season() first.")
    return _STATE


def Start_Season(seed=None, Roster=None, ArchivePath=None):
    """Start a fresh historical replay."""
    global _STATE
    _STATE = Season(seed, Roster, ArchivePath)
    return _STATE.snapshot()


def Do_Next_GameWeek(Output, Print=False):
    """Apply neural-network logits, simulate a gameweek and return data/reward/done/official average points."""
    return _season().step(Output,Print)


def End_Season():
    """Return net points earned so far; starting a new season resets everything."""
    return _season().total


def Get_Current_Points():
    """Return cumulative net FPL points without ending or resetting the season."""
    return _season().total


def Is_Season_Finished():
    """Return True after the final gameweek has been simulated."""
    return _STATE is not None and _STATE.week > 38


def Get_Last_Result():
    return deepcopy(_season().last_result)


def Get_Season_History():
    return deepcopy(_season().history)


def Print_Last_Result(result=None):
    result = Get_Last_Result() if result is None else result
    if result is None:
        return
    print(f"\nGAMEWEEK {result['Gameweek']}")
    for p in result["Players"]:
        transfer = f"Yes -> {p['Replacement']}" if p["Transfer"] else "No"
        print(f"{p['Name']}: Transfer: {transfer} | {p['Role']} | {p['Points']} pts")
    for c, used in result["Chips"].items():
        extra = f" ({result['Captain']})" if c=="TripleCaptain" and used else ""
        print(f"{c}: {'Yes' if used else 'No'}{extra}")
    print(f"Points: {result['GrossPoints']} | Transfer penalty: {result['TransferPenalty']} | "
          f"Reward: {result['Reward']} | Season total: {result['SeasonPoints']}")
    print(f"Average: {result['AveragePoints']} | Error: {result['Error']} | Extra transfers: {result['ExtraTransfers']}")


if __name__ == "__main__":
    data = Start_Season(seed=42)
    rng = random.Random(42)
    done = False
    while not done:
        # Random outputs demonstrate the interface, not a trained manager.
        output = [rng.uniform(-1,1) for _ in range(OUTPUT_COUNT)]
        data, reward, done, average = Do_Next_GameWeek(output, Print=data["Global"]["Gameweek"]==1)
    print("Final season points:", End_Season())

