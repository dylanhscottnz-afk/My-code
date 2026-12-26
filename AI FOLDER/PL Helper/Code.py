import json
import math
import random
from pathlib import Path

from Season_Simulator import (
    Start_Season, Do_Next_GameWeek, End_Season,
    Get_Inputs, Get_Last_Result, Print_Last_Result
)

def Find_File(Name):
  workspace = Path(".")
  AllJsonFiles = list(workspace.rglob("*.json"))
  for File in AllJsonFiles:
    if File.name == Name:
      return File
  return None


def Load_File(Name):
  with open(Name, "r", encoding="utf-8") as file:
    data = json.load(file)
  return {int(k) if k.isdigit() else k: v for k, v in data.items()}

def Write_File_Contents(file_path, info):
    if file_path is None:
        print("Cannot save: no file path provided.")
        return
    with open(file_path, "w", encoding="utf-8") as file:
        json.dump(info, file, indent=4)

Data_Table = Load_File(Find_File("PL_Player_Data.json"))
Epochs = 1000
lr = 0.01
TRAIN = True
Use_Pre_data = False
Network = {}
inputN = 15007
H1n = 256
H2n = 128
H3n = 64
OutputN = 9080



def Use_Ai(Table, Inputs):
    def run_layer(prefix, prev_values, use_relu=True):
        outputs = []
        i = 0
        while f"{prefix}{i}" in Table:
            neuron = Table[f"{prefix}{i}"]
            total = neuron["bias"]
            for w_idx, val in enumerate(prev_values):
                total += val * neuron[f"w{w_idx}"]
            
            if use_relu:
                outputs.append(max(0.0, total))
            else:
                outputs.append(total)
            i += 1
        return outputs

    h1_out = run_layer("H1_N", Inputs, use_relu=True)
    current_values = h1_out

    h2_out = []
    if "H2_N0" in Table:
        h2_out = run_layer("H2_N", current_values, use_relu=True)
        current_values = h2_out

    h3_out = []
    if "H3_N0" in Table:
        h3_out = run_layer("H3_N", current_values, use_relu=True)
        current_values = h3_out

    output_out = run_layer("Output_N", current_values, use_relu=False)

    return output_out, h1_out, h2_out, h3_out, Inputs





def Create__Network(InputNum, H1Num, H2Num, H3Num, OutputNum):

    Table = {}

    def Create_Weights(Neurons, Weights, DictName):
        for i in range(Neurons):
            Table[f"{DictName}{i}"] = {}
            for w in range(Weights):
                Table[f"{DictName}{i}"][f"w{w}"] = random.gauss(0, math.sqrt(2 / Weights))
            Table[f"{DictName}{i}"]["bias"] = 0

    Create_Weights(H1Num, InputNum, "H1_N")

    if H2Num != 0:
        Create_Weights(H2Num, H1Num, "H2_N")
        if H3Num != 0:
            Create_Weights(H3Num, H2Num, "H3_N")
            Create_Weights(OutputNum, H3Num, "Output_N")
        else:
            Create_Weights(OutputNum, H2Num, "Output_N")
    else:
        Create_Weights(OutputNum, H1Num, "Output_N")

    return Table

if TRAIN:
    
    if Use_Pre_data:
        Network = Load_File("Network.json")
    else:
        Network = Create__Network(15007, 256, 128, 64, 9080)
    
    for epoch in range(1):
        Money = Data_Table["Global"]["Moeny"]
        FreeTransfers = Data_Table["Global"]["FreeTransfers"]
        Gameweek = Data_Table["Global"]["Gameweek"]
        Wildcard = Data_Table["Global"]["Wildcard"]
        FreeHit = Data_Table["Global"]["FreeHit"]
        TripleCaptain = Data_Table["Global"]["TripleCaptain"]
        BenchBoost = Data_Table["Global"]["BenchBoost"]
        for PlayerID in set(Data_Table):
            InMyTeam = Data_Table[str(PlayerID)]["InMyTeam"]
            Price = Data_Table[str(PlayerID)]["Price"]
            Position = Data_Table[str(PlayerID)]["Position"]
            Last5Points = Data_Table[str(PlayerID)]["Last5Points"]
            Next3Opponents = Data_Table[str(PlayerID)]["Next3Opponents"]
            OpponentPositions = Data_Table[str(PlayerID)]["OpponentPositions"]
            Club = Data_Table[str(PlayerID)]["Club"]
            ClubForm = Data_Table[str(PlayerID)]["ClubForm"]
            Available = Data_Table[str(PlayerID)]["Available"]
            Starter = Data_Table[str(PlayerID)]["Starter"]
            HomeAway = Data_Table[str(PlayerID)]["HomeAway"]
            ClubPosition = Data_Table[str(PlayerID)]["ClubPosition"]
            AverageMinutes = Data_Table[str(PlayerID)]["AverageMinutes"]
            PointsPerGame = Data_Table[str(PlayerID)]["PointsPerGame"]
            SellingPrice = Data_Table[str(PlayerID)]["SellingPrice"]
            
            outputs, h1_out, h2_out, h3_out, Inputs = Use_Ai(Network)