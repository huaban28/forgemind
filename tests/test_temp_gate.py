import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import temp_gate

PLA = {"material": "PLA", "bed_type": "High Temp Plate", "bed_temp_initial": 60,
       "bed_temp": 60, "nozzle_temp_initial": 220, "nozzle_temp": 210}

def test_good_config_passes():
    cfg = {"curr_bed_type": "High Temp Plate", "bed_temp_initial": 60, "bed_temp": 60,
           "nozzle_temp_initial": 220, "nozzle_temp": 210}
    assert temp_gate.check_config(PLA, cfg) == []

def test_cool_plate_35c_refused():
    cfg = {"curr_bed_type": "Cool Plate", "bed_temp_initial": 35, "bed_temp": 35,
           "nozzle_temp_initial": 220, "nozzle_temp": 210}
    assert temp_gate.check_config(PLA, cfg)

def test_unset_bed_type_refused():
    assert temp_gate.check_config(PLA, {"bed_temp": 60})

def test_gcode_good():
    assert temp_gate.check_gcode(PLA, "M190 S60\nM109 S220\nM104 S210\nM104 S0\n") == []

def test_gcode_bad_bed_refused():
    assert temp_gate.check_gcode(PLA, "M190 S35\nM109 S220\n")

def test_gcode_missing_bed_refused():
    assert temp_gate.check_gcode(PLA, "M109 S220\n")
