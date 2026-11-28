import csv
from datetime import datetime
from pathlib import Path

def parse_dt(val: str) -> datetime:
    return datetime.fromisoformat(val.strip())

def read_csv(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))

def calculate_shift(shift_dir: str | Path, shift_id: str | None = None) -> dict:
    folder = Path(shift_dir)
    shifts = read_csv(folder / "shifts.csv")
    shift = next((s for s in shifts if not shift_id or s["shift_id"] == shift_id), shifts[0])
    sid = shift["shift_id"]

    planned_sec = float(shift["planned_seconds"])
    ideal_cycle = float(shift["ideal_cycle_s"])
    cavities = float(shift["active_cavities"])
    target_good = int(shift["target_good"])

    states = [r for r in read_csv(folder / "states.csv") if r["shift_id"] == sid]
    quality = next(r for r in read_csv(folder / "quality.csv") if r["shift_id"] == sid)
    messages = [r for r in read_csv(folder / "messages.csv") if r["shift_id"] == sid]
    notes = [r for r in read_csv(folder / "notes.csv") if r["shift_id"] == sid]

    run_sec = 0.0
    stop_sec = 0.0
    downtimes = []

    for st in states:
        dur = (parse_dt(st["end"]) - parse_dt(st["start"])).total_seconds()
        if st["state"] == "RUN":
            run_sec += dur
        elif st["state"] == "STOP":
            stop_sec += dur
            s_start, s_end = parse_dt(st["start"]), parse_dt(st["end"])
            matched_msgs = [
                m for m in messages
                if (s_start.timestamp() - 180) <= parse_dt(m["time"]).timestamp() <= s_end.timestamp()
            ]
            matched_notes = [
                n for n in notes
                if parse_dt(n["start"]) <= s_end and parse_dt(n["end"]) >= s_start
            ]
            downtimes.append({
                "record_id": st["record_id"],
                "start": st["start"],
                "end": st["end"],
                "duration_min": round(dur / 60, 2),
                "category": "не определено",
                "explanation": "",
                "messages": matched_msgs,
                "notes": matched_notes,
            })

    unknown_sec = max(0.0, planned_sec - (run_sec + stop_sec))
    produced = int(quality["produced"])
    rejected = int(quality["rejected"])
    good = produced - rejected
    underproduction = max(0, target_good - good)

    availability = (run_sec / planned_sec) if planned_sec > 0 else 0.0
    ideal_run_sec = (produced * ideal_cycle) / cavities
    performance = (ideal_run_sec / run_sec) if run_sec > 0 else 0.0
    quality_rate = (good / produced) if produced > 0 else 0.0
    oee = availability * performance * quality_rate

    return {
        "machine_id": shift["machine_id"],
        "shift_id": sid,
        "product": shift["product"],
        "scope": quality.get("scope", "whole_shift"),
        "planned_min": round(planned_sec / 60, 2),
        "run_min": round(run_sec / 60, 2),
        "confirmed_stop_min": round(stop_sec / 60, 2),
        "unknown_min": round(unknown_sec / 60, 2),
        "target_good": target_good,
        "produced": produced,
        "good": good,
        "rejected": rejected,
        "underproduction": underproduction,
        "availability_pct": round(availability * 100, 2),
        "performance_pct": round(performance * 100, 2),
        "quality_pct": round(quality_rate * 100, 2),
        "oee_pct": round(oee * 100, 2),
        "downtimes": downtimes,
    }
    