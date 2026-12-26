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

Epochs = 100
TRAIN = True
Train_From_scratch = True
AI_Weights = {}
Learning_Rate = 0.007
InputN = 1536
H1n = 128
H2n = 128
H3n = 64
OutputN = 1000
if Train_From_scratch == False:
    AI_Weights = Load_File(Find_File("Weights.json"))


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

    return OuputAns, H3Ans, H2Ans, H1Ans, Inputs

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


def Train(Text):
    global AI_Weights

    def Values_To_Token(Values):
        for Token, Embedding in Phrase_Values.items():
            if Embedding == Values:
                return Token
        return None

    def Tokens_To_Text(Tokens):
        Text = []
        id_to_str = {v: k for k, v in Phrases.items()}
        for token in Tokens:
            Tex = id_to_str.get(token)
            Text.append(Tex)
        return Text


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
                if Text[0] in Phrases:
                    Result.append(Text[0])
                Text = Text[1:]

        if ReturnNum:
            for i in range(len(Result)):
                Result[i] = Make_Phrase_Token(Result[i])

        return Result

    def ValueAnise(Tokens):
        Table = []
        for i in range(len(Tokens)):
            Table.extend(Phrase_Values[str(Tokens[i])])
        return Table

    if Train_From_scratch:
        AI_Weights = Create__Network(InputN, H1n, H2n, H3n, OutputN)

    run = 0
    for epoch in range(Epochs):
        Items = list(Text.items())
        random.shuffle(Items)
        for Sentance, Description in Items:
            run += 1
            Tokenised_Description = Tokenize(Description, True)
            Tokenised_Sentance = Tokenize(Sentance, True)
            Writen_sentance = []
            Valued_Description = ValueAnise(Tokenised_Description)

            for l in range(len(Tokenised_Sentance)):

                Ans, H3Ans, H2Ans, H1Ans, Inputs = Use_AI(Valued_Description, ValueAnise(Tokenised_Sentance[:l]), AI_Weights)
                if not all(math.isfinite(x) for x in Ans):
                    raise ValueError("Invalid network output")
                Loss = -math.log(max(Ans[Tokenised_Sentance[l]], 1e-15))
                print(f"Target: {Tokens_To_Text([Tokenised_Sentance[l]])} | Prediction: {Tokens_To_Text([Ans.index(max(Ans))])} | Loss: {Loss:.4f}")
                Writen_sentance.append(Ans.index(max(Ans)))
                Output_Error = Ans.copy()
                Output_Error[Tokenised_Sentance[l]] -= 1
                if Tokenised_Sentance[l] == Phrases[" "]:
                    Output_Error = [Error * 0.2 for Error in Output_Error]

                H3_Error = []
                for i in range(H3n):
                    Error = 0
                    for j in range(OutputN):
                        Error += Output_Error[j] * AI_Weights[f"Output_N{j}"][f"w{i}"]
                    if H3Ans[i] <= 0:
                        Error = 0
                    H3_Error.append(Error)

                H2_Error = []
                for i in range(H2n):
                    Error = 0
                    for j in range(H3n):
                        Error += H3_Error[j] * AI_Weights[f"H3_N{j}"][f"w{i}"]
                    if H2Ans[i] <= 0:
                        Error = 0
                    H2_Error.append(Error)

                H1_Error = []
                for i in range(H1n):
                    Error = 0
                    for j in range(H2n):
                        Error += H2_Error[j] * AI_Weights[f"H2_N{j}"][f"w{i}"]
                    if H1Ans[i] <= 0:
                        Error = 0
                    H1_Error.append(Error)

                Input_Error = []
                for i in range(InputN):
                    Error = 0
                    for j in range(H1n):
                        Error += H1_Error[j] * AI_Weights[f"H1_N{j}"][f"w{i}"]
                    Input_Error.append(Error)

                for i, Token in enumerate(Tokenised_Description[:32]):
                    for j in range(16):
                        Phrase_Values[str(Token)][j] -= Learning_Rate * Input_Error[i * 16 + j]

                for i, Token in enumerate(Writen_sentance[:l][-64:]):
                    for j in range(16):
                        Phrase_Values[str(Token)][j] -= Learning_Rate * Input_Error[512 + i * 16 + j]

                Valued_Description = ValueAnise(Tokenised_Description)

                for i in range(OutputN):
                    for j in range(H3n):
                        AI_Weights[f"Output_N{i}"][f"w{j}"] -= Learning_Rate * Output_Error[i] * H3Ans[j]
                    AI_Weights[f"Output_N{i}"]["bias"] -= Learning_Rate * Output_Error[i]

                for i in range(H3n):
                    for j in range(H2n):
                        AI_Weights[f"H3_N{i}"][f"w{j}"] -= Learning_Rate * H3_Error[i] * H2Ans[j]
                    AI_Weights[f"H3_N{i}"]["bias"] -= Learning_Rate * H3_Error[i]

                for i in range(H2n):
                    for j in range(H1n):
                        AI_Weights[f"H2_N{i}"][f"w{j}"] -= Learning_Rate * H2_Error[i] * H1Ans[j]
                    AI_Weights[f"H2_N{i}"]["bias"] -= Learning_Rate * H2_Error[i]

                for i in range(H1n):
                    for j in range(InputN):
                        AI_Weights[f"H1_N{i}"][f"w{j}"] -= Learning_Rate * H1_Error[i] * Inputs[j]
                    AI_Weights[f"H1_N{i}"]["bias"] -= Learning_Rate * H1_Error[i]

            print(f"{Tokens_To_Text(Writen_sentance)} | {''.join(Tokens_To_Text(Writen_sentance))}")

    Weights_File = Find_File("Weights.json")
    Write_File_Contents(Weights_File, AI_Weights)

    Phrase_Values_File = Find_File("Phrase_Values.json")
    Write_File_Contents(Phrase_Values_File, Phrase_Values)


if TRAIN:
    Train(dict(list(Book.items())[:1]))
else:
    AI_Weights = Load_File(Find_File("Weights.json"))