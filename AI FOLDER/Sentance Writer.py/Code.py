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
  return {int(k) if k.isdigit() else k: v for k, v in data.items()}
def Write_File_Contents(file_path, info):
    if file_path is None:
        print("Cannot save: no file path provided.")
        return
    with open(file_path, "w", encoding="utf-8") as file:
        json.dump(info, file, indent=4)

Phrases = Load_File(Find_File("Phrases.json"))
Phrase_Values = Load_File(Find_File("Phrase_Values.json"))
Book = Load_File(Find_File("Book.json"))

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
            Table.append(Phrase_Values[Tokens[i]])
        return Table
    
    Create__Network(1,536, 128, 128, 64, 1000)
    
    for epoch in range(1):
        for i in set(Text):
            Tokenised_Description = Tokenize(Book[i], False)
            Valued_Description = ValueAnise(Tokenised_Description)