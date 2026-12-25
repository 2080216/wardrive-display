#!/usr/bin/env python3
"""
Build data/owner_aircraft.json.gz: US aircraft owned by federal, state, county, city
and other government bodies, and TV / radio news helicopters. aircraftdb.py reads it
offline, for the aircraft alerts.

Source: the FAA's public registry (ReleasableAircraft.zip, about 70 MB). Run this again
now and then to pick up sales and new aircraft:

  python3 bin/build-owner-aircraft.py              download it and rebuild the list
  python3 bin/build-owner-aircraft.py FILE.zip     use a copy you already have

Government = the FAA's own owner type "Government", or an unmistakable name (CITY OF ...).
Left out: universities and other schools (mostly training aircraft), and small drones,
which don't send ADS-B. News = helicopters of broadcasters and of the companies that fly
for them; one leased under an unrelated company name can't be told apart.

Standard library only.
"""

import csv
import gzip
import io
import json
import os
import re
import sys
import tempfile
import urllib.request
import zipfile

URL = "https://registry.faa.gov/database/ReleasableAircraft.zip"
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data", "owner_aircraft.json.gz")

STATES = ("ALABAMA|ALASKA|ARIZONA|ARKANSAS|CALIFORNIA|COLORADO|CONNECTICUT|DELAWARE|FLORIDA|GEORGIA|HAWAII|IDAHO|"
          "ILLINOIS|INDIANA|IOWA|KANSAS|KENTUCKY|LOUISIANA|MAINE|MARYLAND|MASSACHUSETTS|MICHIGAN|MINNESOTA|"
          "MISSISSIPPI|MISSOURI|MONTANA|NEBRASKA|NEVADA|NEW HAMPSHIRE|NEW JERSEY|NEW MEXICO|NEW YORK|NORTH CAROLINA|"
          "NORTH DAKOTA|OHIO|OKLAHOMA|OREGON|PENNSYLVANIA|RHODE ISLAND|SOUTH CAROLINA|SOUTH DAKOTA|TENNESSEE|TEXAS|"
          "UTAH|VERMONT|VIRGINIA|WASHINGTON|WEST VIRGINIA|WISCONSIN|WYOMING|PUERTO RICO")
SCHOOL = re.compile(r"\b(UNIV\w*|COLLEGE|SCHOOLS?|INSTITUTE OF TECH\w*|REGENTS|ACADEMY|CAREER|VOCATIONAL|"
                    r"EDUCATION\w*|TRUSTEES|TECHNICAL|TECH CENTER|ACAD|EXTENSION|EXPERIMENT STATION|MUSEUM|"
                    r"(FLYING|AERO) (CLUB|ACTIVITY)|FLYING AGGIES)\b")
FEDERAL = re.compile(
    r"^(THE )?(N\.A\.S\.A|US|USA|U S|U S A|UNITED STATES|USDA|USAF|USDI|USFS|USFWS|NASA|NOAA|FAA|FBI|DEA|DOI|DOJ|DHS|DOE|NAVAL|NAVY|"
    r"NATIONAL (AERO\w*|OCEANIC|PARK|SCIENCE|NUCLEAR|INSTITUTE|GUARD)|FEDERAL|TENNESSEE VALLEY|REDSTONE|SMITHSONIAN|"
    r"DRUG ENFORCEMENT|BUREAU OF|CUSTOMS|ARMY|AIR FORCE|MARINE CORPS|MISSILE DEFENSE|BONNEVILLE POWER|WESTERN AREA POWER)\b|"
    r"\b(DEPT|DEPARTMENT) OF (THE )?(HOMELAND|JUSTICE|INTERIOR|AGRICULTURE|ENERGY|DEFENSE|ARMY|NAVY|AIR ?FORCE|"
    r"COMMERCE|TREASURY|STATE$|STATE )|\b(US|U S) (ARMY|NAVY|MARSHALS?|COAST GUARD|FOREST|FISH|GEOLOGICAL|CUSTOMS)\b")
CITY = re.compile(r"^(THE )?(CITY|TOWN|TOWNSHIP|VILLAGE|MUNICIPALITY) (OF|AND|&)\b|\b(CITY|TOWN|TOWNSHIP|VILLAGE) OF\b|"
                  r"\bMUNICIPAL\b|\bCITY (POLICE|FIRE)\b|\bMETROPOLITAN POLICE\b")
COUNTY = re.compile(r"\b(COUNTY|COUNTIES|SHERR?IFF\w*|PARISH|BOROUGH|MIAMI[ -]DADE)\b")
STATE = re.compile(r"^(THE )?(STATE|COMMONWEALTH|TERRITORY) OF\b|\b(STATE (POLICE|PATROL|HIGHWAY|TROOPERS)|HIGHWAY PATROL)\b|"
                   rf"\b({STATES})\b")
POLICE = re.compile(r"\bPOLICE\b|\bFIRE (DEPT|DEPARTMENT)\b")
# Owners the FAA has under another type but whose name leaves no doubt.
PLAIN = re.compile(rf"^(CITY|COUNTY|TOWN|VILLAGE) OF [A-Z .'-]+$|^STATE OF ({STATES})\b|\bSHERIFF'?S? (OFFICE|DEPT|DEPARTMENT)\b|"
                   r"\bPOLICE (DEPT|DEPARTMENT)\b|\bHIGHWAY PATROL$|\bSTATE (POLICE|PATROL)$")
PRIVATE = re.compile(r"\b(LLC|L L C|INC|CORP|CO|LTD|LP|FOUNDATION|ASSOCIATION|ASSN|CLUB|TRUSTEE|TRUST|BANK|MUSEUM|RETIRED)\b")
NEWS = re.compile(
    r"^(HELICOPTERS INC|US HELICOPTERS INC|SKY HELICOPTERS INC|HELINET AVIATION\b.*|ABC INC(/DWSS)?|ABC NEWS|COX MEDIA GROUP.*|"
    r"NEXSTAR (MEDIA|BROADCASTING)\b.*|TTWN MEDIA\b.*|TEGNA\b.*|SINCLAIR (BROADCAST|TELEVISION)\b.*|HEARST (TELEVISION|STATIONS)\b.*|"
    r"SCRIPPS (MEDIA|BROADCAST\w*)\b.*|GRAY (MEDIA|TELEVISION)\b.*|NBC\b.*|NBCUNIVERSAL\b.*|CBS\b.*|FOX (TELEVISION|NEWS)\b.*|"
    r"TELEMUNDO\b.*|UNIVISION\b.*|CHOPPER \d\d? LLC|SAN ANTONIO EXPRESS NEWS)$|"
    r"\b[KW][A-Z]{2,3}[ -]TV\b|\bTELEVISION\b|\bNEWSCOPTER\b|\bBROADCASTING CO(RP\w*)?\b")

KEEP = {"US", "USA", "USDA", "NASA", "NOAA", "FAA", "FBI", "DEA", "TV", "LLC", "ABC", "NBC", "CBS", "OKC", "INL", "II",
        "III", "APHIS", "WS", "ATOC", "FEPP", "USAF", "DBA", "NYC", "NYPD", "LAPD", "TTWN", "DC", "NM", "FL", "TX"}
SMALL = {"OF", "THE", "AND", "FOR", "IN"}


def pretty(name):
    name = re.sub(r"\bU S\b", "US", " ".join(name.split()))
    out = []
    for i, w in enumerate(re.split(r"([ /-])", name)):
        if w in KEEP or re.fullmatch(r"[KW][A-Z]{2,3}(?= ?)", w) and re.search(rf"\b{w}[ -]TV\b", name):
            out.append(w)
        else:
            out.append(w.lower() if w in SMALL and i else w[:1] + w[1:].lower())
    return "".join(out).rstrip(" &")


def group(name, gov, heli):
    """'federal', 'state', 'county', 'city', 'other', 'news' or None."""
    if heli and not gov and NEWS.search(name):
        return "news"
    if not gov and (PRIVATE.search(name) or not PLAIN.search(name)):
        return None
    if SCHOOL.search(name):
        return None
    if re.match(r"(THE )?(STATE|COMMONWEALTH) OF\b", name):
        return "state"
    if re.search(r"\b(NATION|TRIBES?|TRIBAL)\b", name):
        return "other"
    if CITY.search(name):
        return "city"
    if COUNTY.search(name):
        return "county"
    if "CONSUM" in name:         # Florida's Department of Agriculture and Consumer Services, spelled many ways
        return "state"
    if re.match(rf"({STATES})\b.*\bDEPT|({STATES})\b.*\bDEPART", name):
        return "state"
    if FEDERAL.search(name):
        return "federal"
    if STATE.search(name):
        return "state"
    return "city" if POLICE.search(name) else "other"


def build(path):
    out = {}
    with zipfile.ZipFile(path) as z:
        def rows(member):
            rd = csv.reader(io.TextIOWrapper(z.open(member), encoding="utf-8-sig", errors="replace"))
            head = [h.strip() for h in next(rd)]
            for r in rd:
                if len(r) >= len(head) - 1:
                    yield dict(zip(head, (x.strip() for x in r)))
        drones = {r["CODE"] for r in rows("ACFTREF.txt") if r.get("AC-WEIGHT") == "CLASS 4"}
        for r in rows("MASTER.txt"):
            hx, name = r["MODE S CODE HEX"].upper(), " ".join(r["NAME"].split())
            if not re.fullmatch(r"[0-9A-F]{6}", hx) or not name or r["MFR MDL CODE"] in drones \
                    or r["TYPE REGISTRANT"] == "1":     # private persons never go in
                continue
            g = group(name, r["TYPE REGISTRANT"] == "5", r["TYPE AIRCRAFT"] == "6")
            if g:
                out[hx] = [g, pretty(name)]
    return out


def main():
    if len(sys.argv) > 1:
        out = build(sys.argv[1])
    else:
        print("Downloading the FAA registry (about 70 MB) ...")
        with tempfile.TemporaryFile() as tmp:
            req = urllib.request.Request(URL, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=60) as r:
                while chunk := r.read(1 << 20):
                    tmp.write(chunk)
            out = build(tmp)
    if len(out) < 1000:
        sys.exit(f"Only {len(out)} aircraft found; the FAA file may have changed. Kept the old list.")
    owners = sorted({tuple(v) for v in out.values()})
    at = {o: i for i, o in enumerate(owners)}
    body = {"owners": owners, "aircraft": {h: at[tuple(v)] for h, v in sorted(out.items())}}
    tmp = OUT + ".tmp"
    with open(tmp, "wb") as fh:
        fh.write(gzip.compress(json.dumps(body, separators=(",", ":")).encode(), mtime=0))
    os.replace(tmp, OUT)
    count = {}
    for g, _ in out.values():
        count[g] = count.get(g, 0) + 1
    print(f"{len(out)} aircraft: " + ", ".join(f"{n} {g}" for g, n in sorted(count.items())))


if __name__ == "__main__":
    main()
