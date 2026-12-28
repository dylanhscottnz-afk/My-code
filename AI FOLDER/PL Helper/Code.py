
import json
import math
import random
import numpy as  np
from pathlib import Path

from Season_Simulator import (
    Start_Season,
    Get_Inputs,
    Do_Next_GameWeek,
    Get_Current_Points,
    Is_Season_Finished,
    End_Season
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

Data_Table = {}
Epochs = 1000
lr = 0.01
TRAIN = True
Use_Pre_data = False
Network = {}
InputN = 22282
H1n = 256
H2n = 128
H3n = 64
OutputN = 13445


def Use_AI(Inputs, Network):
    H1Ans = []
    H2Ans = []
    H3Ans = []
    OutputAns = []

    for i in range(H1n):
        Neuron = Network[f"H1_N{i}"]
        Num = Neuron["bias"]

        for l in range(InputN):
            Num += Inputs[l] * Neuron[f"w{l}"]

        H1Ans.append(max(0, Num))

    for i in range(H2n):
        Neuron = Network[f"H2_N{i}"]
        Num = Neuron["bias"]

        for l in range(H1n):
            Num += H1Ans[l] * Neuron[f"w{l}"]

        H2Ans.append(max(0, Num))

    for i in range(H3n):
        Neuron = Network[f"H3_N{i}"]
        Num = Neuron["bias"]

        for l in range(H2n):
            Num += H2Ans[l] * Neuron[f"w{l}"]

        H3Ans.append(max(0, Num))

    for i in range(OutputN):
        Neuron = Network[f"Output_N{i}"]
        Num = Neuron["bias"]

        for l in range(H3n):
            Num += H3Ans[l] * Neuron[f"w{l}"]

        OutputAns.append(Num)

    return OutputAns, H3Ans, H2Ans, H1Ans


def Update_Parameters(Network, Inputs, H1Ans, H2Ans, H3Ans,
                      Outputs, Actions, Reward, Baseline, Noise):

    Advantage = (Reward - Baseline) / 20

    D4 = [
        Advantage * (Actions[i] - Outputs[i]) / Noise**2
        for i in range(OutputN)
    ]

    D3 = [
        sum(D4[j] * Network[f"Output_N{j}"][f"w{i}"]
            for j in range(OutputN))
        if H3Ans[i] > 0 else 0
        for i in range(H3n)
    ]

    D2 = [
        sum(D3[j] * Network[f"H3_N{j}"][f"w{i}"]
            for j in range(H3n))
        if H2Ans[i] > 0 else 0
        for i in range(H2n)
    ]

    D1 = [
        sum(D2[j] * Network[f"H2_N{j}"][f"w{i}"]
            for j in range(H2n))
        if H1Ans[i] > 0 else 0
        for i in range(H1n)
    ]

    Layers = [
        ("Output_N", D4, H3Ans),
        ("H3_N", D3, H2Ans),
        ("H2_N", D2, H1Ans),
        ("H1_N", D1, Inputs)
    ]

    Norm = math.sqrt(sum(
        sum(d**2 for d in Deltas) *
        (1 + sum(v**2 for v in Values))
        for _, Deltas, Values in Layers
    ))

    Scale = min(1, 5 / max(Norm, 0.000001))

    for Layer, Deltas, Values in Layers:
        for i, Delta in enumerate(Deltas):
            Neuron = Network[f"{Layer}{i}"]

            Change = lr * Delta * Scale

            Neuron["bias"] += Change

            for j, Value in enumerate(Values):
                Neuron[f"w{j}"] += Change * Value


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
        Network = Create__Network(InputN, H1n, H2n, H3n, OutputN)

    Noise = 0.5

    for epoch in range(Epochs):
        Data_Table = Start_Season()

        while not Is_Season_Finished():

            inputs = Get_Inputs(Data_Table)

            outputs, H3Ans, H2Ans, H1Ans = Use_AI(inputs, Network)

            Actions = [
                Output + random.gauss(0, Noise)
                for Output in outputs
            ]

            Data_Table, Reward, Done, Average = Do_Next_GameWeek(Actions, True)

            Error = Average - Reward

            Update_Parameters(
                Network, inputs, H1Ans, H2Ans, H3Ans,
                outputs, Actions, Reward, Average, Noise
            )


            print("Current Points:", Get_Current_Points(), "Average Points:", Average)

        print("Epoch:", epoch, "Final Points:", End_Season())  
    Write_File_Contents("Network.json", Network)