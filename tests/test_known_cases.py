"""Known cases with fixed right answers (framework: Validation rules). Run before EVERY change:
    python tests/test_known_cases.py
Each case is a real story from the site with the answer it must get. Add a case whenever a story is listed (or
missed) wrongly, so the same mistake can never come back unnoticed."""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from engine.network import independent_outlets
from engine import viral

NOW = time.time()


def art(title, source, hours_ago):
    return {"title": title, "source": source, "ts": NOW - hours_ago * 3600, "url": "u", "region": "US"}


def story(title, members):
    outs = independent_outlets(members)
    return {"title": title, "members": members, "outlets": len(outs), "all_outlets": outs, "company": None, "ts": NOW}


MCD = "The items from McDonald’s, Taco Bell and more employees say they’d never order: ‘Absolutely disgusting’"
TBL = "Taco Bell Customers Are 'Grossed Out' After Customer Receives 'Soaking Wet' Tacos In Viral Post: 'Big Wet Diaper'"
TJ = [("Trader Joe's Jewel Tone Mini Totes Split Shoppers Before Dec. 2", "NewsBreak: Local News & Alerts", 60),
      ("How to get a new holiday tote bag from Trader Joe's this week", "The Providence Journal", 40),
      ("Trader Joe's New Holiday Tote Bags Bring The '90s Vibes — But Fans Are Already Complaining", "The Takeout", 36),
      ("Trader Joe's New Holiday Tote Bags Bring The '90s Vibes — But Fans Are Already Complaining", "The Takeout - Food is delicious.", 36),
      ("Trader Joe's is dropping new jewel-tone tote bags. Here's when to get one", "Asbury Park Press", 30),
      ("How to get a Trader Joe's Jewel Tone tote bag this December", "Cape Cod Times", 20),
      ("'Jewel tone' Trader Joe's tote bags dropping soon. Where to get one", "Hillsdale Daily News", 14),
      ("Trader Joe's tote bags hitting Michigan stores. When to get yours", "AOL.com", 14),
      ("Trader Joe's Shoppers Mock New Holiday Mini Tote Bags Over Bizarre Designs: 'This Is '90s Kids Clothes-Toned'", "Fashion Times UK", 5),
      ("Trader Joe's new Jewel Tone tote bags drop today. See colors, prices", "Democrat and Chronicle", 2)]

CASES = [
    # (name, story, check, expected)
    ("McDonald's 'never order': NY Post + its Yahoo copy = 1 outlet",
     story(MCD, [art(MCD, "New York Post", 30), art(MCD.replace("Absolutely", "absolutely"), "Yahoo", 30)]),
     "outlets", 1),
    ("McDonald's 'never order' is not listed as viral",
     story(MCD, [art(MCD, "New York Post", 30), art(MCD.replace("Absolutely", "absolutely"), "Yahoo", 30)]),
     "viral", False),
    ("Taco Bell 'wet tacos': SheFinds + its NewsBreak copy = 1 outlet",
     story(TBL, [art(TBL, "SheFinds", 3), art(TBL, "NewsBreak: Local News & Alerts", 3)]),
     "outlets", 1),
    ("Taco Bell 'wet tacos' is not listed as viral",
     story(TBL, [art(TBL, "SheFinds", 3), art(TBL, "NewsBreak: Local News & Alerts", 3)]),
     "viral", False),
    ("Trader Joe's totes: 9 outlets with their own story (The Takeout's copy counts once)",
     story(TJ[2][0], [art(*x) for x in TJ]),
     "outlets", 9),
]


def run():
    ok = 0
    for name, s, check, expected in CASES:
        got = s["outlets"] if check == "outlets" else viral.candidate(s, NOW)[0]
        mark = "ok " if got == expected else "FAIL"
        ok += got == expected
        print(f"{mark} {name}: got {got}, expected {expected}")
    print(f"{ok}/{len(CASES)} known cases correct")
    return ok == len(CASES)


if __name__ == "__main__":
    sys.exit(0 if run() else 1)
