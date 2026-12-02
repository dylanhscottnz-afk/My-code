import copy
import importlib.util
import json
import math
import os
from pathlib import Path
import random
import sys
import tempfile


def Locate_Environment():
    filename = "2D_Driving_Environment.py"
    local = Path(__file__).resolve().with_name(filename)
    if local.is_file():
        return local
    roots = [local.parent, Path.cwd().resolve()]
    for root in roots:
        matches = sorted(root.rglob(filename))
        if matches:
            return matches[0]
    raise FileNotFoundError(f"Cannot find {filename} in the workspace")


def Find_File():
    return Path(__file__).resolve().with_name("Driving_AI.json")


def Get_File_Contents(file_path):
    if file_path is None or not file_path.exists():
        return None
    with open(file_path, "r", encoding="utf-8") as file:
        data = json.load(file)
        return {int(k) if k.isdigit() else k: v for k, v in data.items()}


def Write_File_Contents(file_path, info):
    if file_path is None:
        print("Cannot save: no file path provided.")
        return
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=file_path.parent,
                                         prefix=file_path.name + ".", delete=False) as file:
            temp_path = Path(file.name)
            json.dump(info, file, indent=4, allow_nan=False)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temp_path, file_path)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def Load_Environment():
    path = Locate_Environment()
    spec = importlib.util.spec_from_file_location("DrivingEnvironment", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


Env = Load_Environment()


def Spawn_Car(Name=None):
    return Env.Spawn_Car(Name)


def Get_Info(CarID):
    return Env.Get_Info(CarID)


def Change_Value(CarID, Speed, Angle):
    return Env.Change_Value(CarID, Speed, Angle)


def Check_Progress(CarID):
    return Env.Check_Progress(CarID)


def Get_Rewards(CarID):
    return Env.Get_Rewards(CarID)


def Update():
    return Env.Update()


def Reset():
    return Env.Reset()


def Start_GUI(UseBrowser=False):
    return Env.Start_GUI(UseBrowser)


def Render():
    return Env.Render()


def Close_GUI():
    return Env.Close_GUI()


def Set_Map(Map_Number):
    return Env.Set_Map(Map_Number)


epochs = 20
lr = 0.08
Clone_Per_Run = 10
Top_Parents = 4
Road_Assist = 0.65
Pace_Assist = 0.8
Road_Input_Blend = 0.25
Reference_Start_Heading = 270.0
Speed_Reward = 0.12
Plateau_Generations = 4
TRAIN = True
TrainWithPreData = True
MaxTime = Env.FIRST_LAP_DEADLINE
Test_Map = 5
Training_Clones = {}
Car_Info = {}


def Create_Random_Weights():
    weights = {
        "Speed_w1": random.uniform(-1, 1),
        "Speed_w2": random.uniform(-1, 1),
        "Speed_w3": random.uniform(-1, 1),
        "Speed_w4": random.uniform(-1, 1),
        "Speed_w5": random.uniform(-1, 1),
        "Speed_bias": random.uniform(-1, 1),
        "Angle_w1": random.uniform(-1, 1),
        "Angle_w2": random.uniform(-1, 1),
        "Angle_w3": random.uniform(-1, 1),
        "Angle_w4": random.uniform(-1, 1),
        "Angle_w5": random.uniform(-1, 1),
        "Angle_bias": random.uniform(-1, 1),
    }
    for n in range(1, 11):
        weights[n] = {
            "w1": random.uniform(-1, 1),
            "w2": random.uniform(-1, 1),
            "w3": random.uniform(-1, 1),
            "w4": random.uniform(-1, 1),
            "w5": random.uniform(-1, 1),
            "bias": random.uniform(-1, 1),
        }
    return weights


def Weight_Slots(Weights):
    for Num in range(1, 11):
        for key in ("w1", "w2", "w3", "w4", "w5", "bias"):
            yield Weights[Num], key
    for layer in ("Speed", "Angle"):
        for key in ("w1", "w2", "w3", "w4", "w5", "bias"):
            yield Weights, f"{layer}_{key}"


def Edit_Weights(Weights, Explore=False, Boost=1):
    Weights = copy.deepcopy(Weights)
    slots = list(Weight_Slots(Weights))
    count, scale = (min(30, 18 + 6*(Boost-1)), lr * 3 * Boost) if Explore else (7, lr)
    for group, key in random.sample(slots, count):
        group[key] += random.uniform(-scale, scale)
    return Weights


def Load_Weights():
    weights = Get_File_Contents(Find_File())
    if weights is None:
        return None
    try:
        valid = all(type(group[key]) in (int, float) and math.isfinite(group[key])
                    for group, key in Weight_Slots(weights))
    except (KeyError, TypeError, OverflowError):
        valid = False
    if not valid:
        raise ValueError("Driving_AI.json is not compatible. Back it up before starting fresh.")
    return weights


Main_Weights = None


def Get_Outputs(Weights, Raycast1, Raycast2, Raycast3, Speed, Angle, Road=None, Guidance=0.0,
                StartAngle=None):
    Raycast1 = min(Raycast1 / 400, 1)
    Raycast2 = min(Raycast2 / 400, 1)
    Raycast3 = min(Raycast3 / 400, 1)
    if StartAngle is None:
        Normalised_Angle = (Angle / 180) - 1
    else:
        Normalised_Angle = (Reference_Start_Heading / 180 - 1
                            + math.sin(math.radians(Angle - StartAngle)) / math.pi)
    if Road is not None:
        Normalised_Angle += Road_Input_Blend * Guidance * (max(-1, min(1, Road / 45)) - Normalised_Angle)

    Answers = {}
    Answers2 = {}

    for Neuron in range(1, 6):
        Ans = math.tanh(
            (Raycast1 * Weights[Neuron]["w1"])
            + (Raycast2 * Weights[Neuron]["w2"])
            + (Raycast3 * Weights[Neuron]["w3"])
            + (Speed * Weights[Neuron]["w4"])
            + (Normalised_Angle * Weights[Neuron]["w5"])
            + Weights[Neuron]["bias"]
        )
        Answers[f"Ans{Neuron}"] = Ans

    for Neuron in range(6, 11):
        Ans = math.tanh(
            (Answers["Ans1"] * Weights[Neuron]["w1"])
            + (Answers["Ans2"] * Weights[Neuron]["w2"])
            + (Answers["Ans3"] * Weights[Neuron]["w3"])
            + (Answers["Ans4"] * Weights[Neuron]["w4"])
            + (Answers["Ans5"] * Weights[Neuron]["w5"])
            + Weights[Neuron]["bias"]
        )
        Answers2[f"Ans{Neuron-5}"] = Ans

    Speed_Ans = (
        math.tanh(
            (Answers2["Ans1"] * Weights["Speed_w1"])
            + (Answers2["Ans2"] * Weights["Speed_w2"])
            + (Answers2["Ans3"] * Weights["Speed_w3"])
            + (Answers2["Ans4"] * Weights["Speed_w4"])
            + (Answers2["Ans5"] * Weights["Speed_w5"])
            + Weights["Speed_bias"]
        )
        + 1
    ) / 2

    Angle_Ans = (
        Angle
        + math.tanh(
            (Answers2["Ans1"] * Weights["Angle_w1"])
            + (Answers2["Ans2"] * Weights["Angle_w2"])
            + (Answers2["Ans3"] * Weights["Angle_w3"])
            + (Answers2["Ans4"] * Weights["Angle_w4"])
            + (Answers2["Ans5"] * Weights["Angle_w5"])
            + Weights["Angle_bias"]
        )
        * 45
    ) % 360

    if Road is not None:
        net_turn = (Angle_Ans - Angle + 180) % 360 - 180
        road_turn = max(-35, min(35, Road))
        Angle_Ans = (Angle + net_turn + Road_Assist * Guidance * (road_turn - net_turn)) % 360
    return Speed_Ans, Angle_Ans


def Create_Clones(Parents, Num_Clones, Boost=1):
    clones = {}
    elite = min(len(Parents), max(1, Num_Clones-1))
    if Boost > 1:
        elite = min(elite, 2)
    for i in range(Num_Clones):
        if i < elite:
            weights = copy.deepcopy(Parents[i])
        else:
            exploratory = (i-elite) % (2 if Boost > 1 else 4) == 0
            weights = Edit_Weights(random.choice(Parents), Explore=exploratory, Boost=Boost)
        clones[f"Clone{i+1}"] = weights
    return clones


def Rank_Result(Progress):
    if Progress["finished"]:
        return (1, -Progress["fastest_lap_time"], Progress["average_speed"])
    return (0, Progress["forward_progress"], Progress["average_speed"])


def Start_Race(Clones, RaceTime):
    global Training_Clones, Car_Info
    Training_Clones = Clones
    Car_Info = {}
    active = list(Clones)
    for Car in active:
        Spawn_Car(Car)
    start_heading = Get_Info(active[0])["angle"]

    for _ in range(RaceTime):
        alive = []
        for Car in active:
            Info = Get_Info(Car)
            if Info["crashed"]:
                continue
            alive.append(Car)
            guidance = Info.get("road_guidance", 0.0)
            road = None
            if guidance:
                centering = math.degrees(math.atan2(Info["road_offset"], 22.0))
                road = (Info["road_heading_error"] - centering + 180) % 360 - 180
            Speed, Angle = Get_Outputs(
                Training_Clones[Car],
                Info["raycast1"],
                Info["raycast2"],
                Info["raycast3"],
                Info["speed"],
                Info["angle"],
                road,
                guidance,
                start_heading,
            )
            aim = Info.get("road_target_angle")
            if Pace_Assist and aim is not None:
                turn = (aim - Angle + 180) % 360 - 180
                Angle = (Angle + Pace_Assist * turn) % 360
                Speed = min(Speed, Info["road_speed_limit"])
            Change_Value(Car, Speed, Angle)
        if not alive:
            break
        active = alive
        Update()
        Render()

    Car_Info = {Car: Check_Progress(Car) for Car in Training_Clones}
    order = sorted(Car_Info, key=lambda Car: Rank_Result(Car_Info[Car]), reverse=True)
    winner = order[0]
    result = Car_Info[winner]
    outcome = "finished" if result["finished"] else "timed out" if result["timed_out"] else "crashed" if result["crashed"] else "time limit"
    print(f"Map leader: {winner} | {outcome} | checkpoint index {result['checkpoint']} | "
          f"{result['forward_progress'] / Env.PIXELS_PER_METRE:.1f} m progress | "
          f"{result['average_speed'] * 3.6 / Env.PIXELS_PER_METRE:.1f} km/h average | "
          f"{result['elapsed']:.2f} s", flush=True)
    return Car_Info


def Rank_Across_Maps(Clones, Results):
    finishes = dict.fromkeys(Clones, 0)
    scores = {car: [] for car in Clones}
    for result in Results:
        best = max(1.0, max(row["forward_progress"] for row in result.values()))
        best_time = min((row["fastest_lap_time"] for row in result.values() if row["finished"]),
                        default=None)
        for car, row in result.items():
            if row["finished"]:
                finishes[car] += 1
                score = best_time / max(0.001, row["fastest_lap_time"])
            else:
                progress = max(0.0, row["forward_progress"])
                coverage = progress / best
                seconds = max(0.001, row["elapsed"])
                useful_kmh = 3.6 * progress / (Env.PIXELS_PER_METRE * seconds)
                speed_ratio = min(1.0, useful_kmh / Env.MAX_SPEED_KMH)
                # Only closely matched distances compete on speed. A short, fast
                # crash cannot beat the car that actually gets through the corner.
                speed_bonus = Speed_Reward * speed_ratio**2 if coverage >= 0.96 else 0.0
                score = coverage + speed_bonus
            scores[car].append(score)
    return sorted(Clones, key=lambda car: (finishes[car], sum(scores[car]), min(scores[car])),
                  reverse=True)


def Update_Progress_Record(previous, result):
    laps = [row["fastest_lap_time"] for row in result.values() if row["finished"]]
    current = (1, -min(laps)) if laps else (0, max(row["forward_progress"] for row in result.values()))
    tolerance = 0.05 if current[0] else Env.PIXELS_PER_METRE
    if (previous is None or current[0] > previous[0]
            or (current[0] == previous[0] and current[1] > previous[1] + tolerance)):
        return current, True
    return previous, False


def Train(Repeats):
    global Main_Weights
    saved = Load_Weights() if TrainWithPreData else None
    Main_Weights = saved if saved is not None else Create_Random_Weights()
    parents = [Main_Weights]
    file = Find_File()
    race_steps = math.ceil(MaxTime / Env.DT)
    maps = [n for n in range(1, 6) if (Env.MAP_DIR / f"map{n}.txt").is_file()]
    if not maps:
        raise FileNotFoundError("No maps found. Run 2D_Driving_Environment.py --setup or add a track to PolyTrack_Maps.")
    rotation = " → ".join(map(str, maps))
    records, stalled = {}, dict.fromkeys(maps, 0)
    print(f"{'Resuming saved weights' if saved is not None else 'Starting with fresh weights'} | {Repeats} generations | Each generation runs all maps: {rotation}", flush=True)
    Start_GUI(False)
    try:
        for generation in range(1, Repeats + 1):
            boost = min(3, 1 + max(stalled.values()) // Plateau_Generations)
            if boost > 1:
                print(f"Progress stalled on at least one map: exploring {boost}× wider mutations.", flush=True)
            clones = Create_Clones(parents, Clone_Per_Run, Boost=boost)
            results = []
            start = (generation - 1) % len(maps)
            for map_number in maps[start:] + maps[:start]:
                print(f"Generation {generation}/{Repeats} | Map {map_number}", flush=True)
                Set_Map(map_number)
                result = Start_Race(clones, race_steps)
                results.append(result)
                records[map_number], improved = Update_Progress_Record(records.get(map_number), result)
                stalled[map_number] = 0 if improved else stalled[map_number]+1
                Reset()
            order = Rank_Across_Maps(clones, results)
            print(f"Generation winner: {order[0]} across {len(maps)} map(s)", flush=True)
            parents = []
            for car in order:
                if clones[car] not in parents:
                    parents.append(clones[car])
                if len(parents) == Top_Parents:
                    break
            Main_Weights = parents[0]
            Write_File_Contents(file, Main_Weights)
        Test_Model(Main_Weights)
    finally:
        Close_GUI()


def Test_Model(Weights=None):
    test_map = Env.MAP_DIR / f"map{Test_Map}.txt"
    if not test_map.is_file():
        print(f"Evaluation skipped: {test_map.name} is missing.", flush=True)
        return
    if Weights is None:
        Weights = Load_Weights()
        if Weights is None:
            raise FileNotFoundError("No Driving_AI.json checkpoint to evaluate.")
    Start_GUI(False)
    try:
        print(f"Evaluation only | Map {Test_Map} | No mutations or weight saves", flush=True)
        Set_Map(Test_Map)
        Start_Race({"Clone1": Weights}, math.ceil(MaxTime / Env.DT))
    finally:
        Reset()
        Close_GUI()


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--epochs", type=int, default=epochs)
    parser.add_argument("--test", action="store_true", help="Evaluate the saved model without training.")
    args = parser.parse_args()
    if args.test or not TRAIN:
        Test_Model()
    else:
        if args.epochs < 1:
            parser.error("--epochs must be at least 1")
        Train(args.epochs)
