#!/usr/bin/env python3
"""Check every rule against the Odoo sources: verify_rules.py 18=<source> 19=<source> 20=<source>

The evidence column of data/upgrade.check.rule.csv says what must be there (+) or must not be there (-) in a series:
    19+ <file or folder> :: <regular expression> ; 20- <file or folder> :: <regular expression>
"""
import csv
import pathlib
import re
import sys

src = {a[:2]: pathlib.Path(a[3:]) for a in sys.argv[1:]}
path = pathlib.Path(__file__).resolve().parent.parent / "scidecs_upgrade_check/data/upgrade.check.rule.csv"
bad = checked = 0
for rule in csv.DictReader(path.open(encoding="utf-8")):
    if rule["evidence"] == "catalogue":  # generated and compared by build_catalogue.py
        continue
    assert rule["series"] in ("18", "19", "20"), rule["code"]
    for claim in rule["evidence"].split(" ; "):
        where, regex = claim.split(" :: ")
        head, rel = where.strip().split(" ", 1)
        place = src[head[:2]] / rel
        files = [place] if place.is_file() else sorted(place.rglob("*.py")) if place.is_dir() else []
        found = any(re.search(regex, f.read_text(encoding="utf-8", errors="replace"), re.M) for f in files)
        checked += 1
        if head[2] == "+" and not found or head[2] == "-" and (found or not files and "osv" not in rel):
            bad += 1
            print("WRONG", rule["code"], claim)
print("%d claims checked, %d wrong" % (checked, bad))
sys.exit(1 if bad else 0)
