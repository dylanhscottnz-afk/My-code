import json
from pathlib import Path
import math
import random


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
    return data


def Write_File_Contents(file_path, info):
    if file_path is None:
        print("Cannot save: no file path provided.")
        return
    with open(file_path, "w", encoding="utf-8") as file:
        json.dump(info, file, indent=4)


Phrases = Load_File(Find_File("Phrases.json"))
Phrase_Values = Load_File(Find_File("Phrase_Values.json"))
Book = Load_File(Find_File("Book.json"))

AI_Weights = {}

InputN = 1536
H1n = 128
H2n = 128
H3n = 64
OutputN = 1000


def Use_AI(Description, CurrentSentance, Table):
    Description = Description[:512]
    CurrentSentance = CurrentSentance[-1024:]

    Description = Description + [0] * (512 - len(Description))
    CurrentSentance = CurrentSentance + [0] * (1024 - len(CurrentSentance))

    Inputs = Description + CurrentSentance

    H1Ans = []
    for i in range(H1n):
        Num = Table[f"H1_N{i}"]["bias"]
        for l in range(len(Inputs)):
            Num += Inputs[l] * Table[f"H1_N{i}"][f"w{l}"]
        H1Ans.append(max(0, Num))

    H2Ans = []
    for i in range(H2n):
        Num = Table[f"H2_N{i}"]["bias"]
        for l in range(len(H1Ans)):
            Num += H1Ans[l] * Table[f"H2_N{i}"][f"w{l}"]
        H2Ans.append(max(0, Num))

    H3Ans = []
    for i in range(H3n):
        Num = Table[f"H3_N{i}"]["bias"]
        for l in range(len(H2Ans)):
            Num += H2Ans[l] * Table[f"H3_N{i}"][f"w{l}"]
        H3Ans.append(max(0, Num))

    OuputAns = []
    for i in range(OutputN):
        Num = Table[f"Output_N{i}"]["bias"]
        for l in range(len(H3Ans)):
            Num += H3Ans[l] * Table[f"Output_N{i}"][f"w{l}"]
        OuputAns.append(Num)

    MaxNum = max(OuputAns)
    Exps = [math.exp(Num - MaxNum) for Num in OuputAns]
    Total = sum(Exps)
    OuputAns = [Num / Total for Num in Exps]

    return OuputAns


def Create__Network(InputNum, H1Num, H2Num, H3Num, OutputNum):

    Table = {}

    def Create_Weights(Neurons, Weights, DictName):
        for i in range(Neurons):
            Table[f"{DictName}{i}"] = {}
            for w in range(Weights):
                Table[f"{DictName}{i}"][f"w{w}"] = random.uniform(-1, 1)
            Table[f"{DictName}{i}"]["bias"] = random.uniform(-1, 1)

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


def Train(Text):
    global AI_Weights

    def Values_To_Token(Values):
        for Token, Embedding in Phrase_Values.items():
            if Embedding == Values:
                return Token
        return None
        


    def Make_Phrase_Token(Text):
        return Phrases[Text]

    def Tokenize(Text, ReturnNum):
        Result = []
        Vocabulary = sorted(Phrases, key=len, reverse=True)

        while Text:
            for Token in Vocabulary:
                if Text.startswith(Token):
                    Result.append(Token)
                    Text = Text[len(Token):]
                    break
            else:
                Result.append(Text[0])
                Text = Text[1:]

        if ReturnNum:
            for i in range(len(Result)):
                Result[i] = Make_Phrase_Token(Result[i])

        return Result

    def ValueAnise(Tokens):
        Table = []
        for i in range(len(Tokens)):
            Table.extend(Phrase_Values[Tokens[i]])
        return Table

    AI_Weights = Create__Network(InputN, H1n, H2n, H3n, OutputN)

    for epoch in range(1):
        for i in range(1):
            Tokenised_Description = Tokenize(Text[i], False)
            Tokenised_Sentance = Tokenize(Text[i], True)
            Writen_sentance = []
            Valued_Description = ValueAnise(Tokenised_Description)
            Ans = Use_AI(Valued_Description, Tokenize("Start", True), AI_Weights)
            for l in range(len(Tokenised_Sentance)-1):
                Ans = Use_AI(Valued_Description, Writen_sentance, AI_Weights)
                Writen_sentance.append(Ans)
            print(Writen_sentance)
Train(Book)