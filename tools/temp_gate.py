#!/usr/bin/env python3
"""Temperature gate: refuse to dispatch a slice whose temperatures do not
match the material profile.

Why this exists: a headless OrcaSlicer slice once defaulted to a
"Cool Plate" bed type (35 C) while the PLA profile required a
"High Temp Plate" at 60 C. The print reported 100% and still failed --
parts warped, detached, and turned into spaghetti. The fix is a gate
that derives expected temperatures ONLY from the material profile and
refuses on any mismatch, including in the G-code actually emitted
(M104/M109 nozzle, M140/M190 bed), not just the slicer config.

Usage:
  temp_gate.py --profile pla.json --config slice-config.json [--gcode plate.gcode]

Profile JSON example (see examples/material-pla.json):
  {"material":"PLA","bed_type":"High Temp Plate",
   "bed_temp_initial":60,"bed_temp":60,
   "nozzle_temp_initial":220,"nozzle_temp":210}

Exit code 0 = pass, 1 = refused (reason on stdout), 2 = usage/IO error.
"""
import argparse, json, re, sys

def check_config(profile, config):
    errs = []
    if config.get("curr_bed_type") != profile["bed_type"]:
        errs.append(f"curr_bed_type {config.get('curr_bed_type')!r} != material bed_type {profile['bed_type']!r}")
    pairs = [("bed_temp_initial", "initial bed temp"), ("bed_temp", "bed temp"),
             ("nozzle_temp_initial", "initial nozzle temp"), ("nozzle_temp", "nozzle temp")]
    for key, label in pairs:
        if key in config and float(config[key]) != float(profile[key]):
            errs.append(f"{label} {config[key]} != required {profile[key]}")
        elif key not in config:
            errs.append(f"{label} missing from slice config (unset is refused)")
    return errs

# M104/M109 S<nozzle>, M140/M190 S<bed>; ignore S0 (heaters off at end).
TEMP_RE = re.compile(r"^\s*M(104|109|140|190)\b[^;]*?\bS(\d+(?:\.\d+)?)", re.M)

def check_gcode(profile, text):
    """Every non-zero heater target in the emitted G-code must be one of
    the profile's allowed temperatures for that heater."""
    allowed_nozzle = {float(profile["nozzle_temp_initial"]), float(profile["nozzle_temp"])}
    allowed_bed = {float(profile["bed_temp_initial"]), float(profile["bed_temp"])}
    errs, seen = [], {"nozzle": set(), "bed": set()}
    for code, val in TEMP_RE.findall(text):
        v = float(val)
        if v == 0:
            continue
        heater = "nozzle" if code in ("104", "109") else "bed"
        seen[heater].add(v)
        allowed = allowed_nozzle if heater == "nozzle" else allowed_bed
        if v not in allowed:
            errs.append(f"G-code M{code} S{val} ({heater}) not in profile {sorted(allowed)}")
    if not seen["bed"]:
        errs.append("G-code never sets a bed temperature (M140/M190 missing)")
    if not seen["nozzle"]:
        errs.append("G-code never sets a nozzle temperature (M104/M109 missing)")
    return errs

def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--profile", required=True)
    ap.add_argument("--config")
    ap.add_argument("--gcode")
    a = ap.parse_args(argv)
    if not a.config and not a.gcode:
        ap.error("give --config and/or --gcode")
    try:
        profile = json.load(open(a.profile))
        errs = []
        if a.config:
            errs += check_config(profile, json.load(open(a.config)))
        if a.gcode:
            errs += check_gcode(profile, open(a.gcode, errors="replace").read())
    except (OSError, ValueError, KeyError) as e:
        print(f"GATE ERROR: {e}"); return 2
    if errs:
        for e in errs:
            print(f"GATE REFUSED: {e}")
        return 1
    print(f"GATE PASS: bed {profile['bed_temp_initial']}/{profile['bed_temp']}C, "
          f"nozzle {profile['nozzle_temp_initial']}/{profile['nozzle_temp']}C")
    return 0

if __name__ == "__main__":
    sys.exit(main())
