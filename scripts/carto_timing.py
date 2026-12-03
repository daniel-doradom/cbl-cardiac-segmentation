"""When did each CARTO VT template happen: before ablation, during it, or after?

For each patient folder it prints
- the CARTO study day relative to the documented NIPS / ablation dates (days only, never
  calendar dates), using the date in the export's "Patient <YYYY_MM_DD>" folder name and the
  private per-patient dates file (``<dates-dir>/<patient>.json``, kept out of Git);
- each PaSo template (name, cycle length) and whether it was saved before the first RF burn,
  during ablation, or after the last burn. Template and RF times share the CARTO clock; RF is
  "on" when VisiTag reports more than 5 W.

Only templates saved before the first burn count as "VT in the EP lab before ablation".

Usage:
    python -I scripts/carto_timing.py data/clinical/carto/nsha02 data/clinical/carto/nsha08 \
        --dates-dir data/clinical/_dates
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
from pathlib import Path

RF_ON_WATTS = 5.0


def parse_day(text: str) -> dt.date | None:
    for fmt in ("%Y_%m_%d", "%Y-%m-%d"):
        try:
            return dt.datetime.strptime(text.strip(), fmt).date()
        except ValueError:
            pass
    return None


def study_day(patient_dir: Path) -> dt.date | None:
    for d in patient_dir.rglob("Patient *"):
        if d.is_dir():
            day = parse_day(d.name[len("Patient "):])
            if day:
                return day
    return None


def documented_days(dates_file: Path) -> dict[str, dt.date]:
    if not dates_file.exists():
        return {}
    data = json.loads(dates_file.read_text())
    out = {}
    for key in ("nips_pre", "ablation", "nips_post"):
        value = data.get(key)
        if isinstance(value, str) and parse_day(value):
            out[key] = parse_day(value)
    return out


def rf_window(export: Path) -> tuple[int, int] | None:
    ablation = export / "VisiTagExport" / "AblationData.txt"
    if not ablation.exists():
        return None
    times = []
    for line in ablation.read_text(errors="replace").splitlines()[1:]:
        f = line.split()
        try:
            if len(f) > 5 and float(f[5]) > RF_ON_WATTS:
                times.append(int(float(f[0])))
        except ValueError:
            continue
    return (min(times), max(times)) if times else None


def templates(export: Path) -> list[tuple[str, str, str, int | None]]:
    paso = export / "PaSoExport"
    rows = []
    if not paso.exists():
        return rows
    for f in sorted(paso.glob("IS*.txt"), key=lambda x: int(re.sub(r"\D", "", x.stem) or 0)):
        lines = f.read_text(errors="replace").splitlines()
        if not lines or not lines[0].startswith("ID"):
            continue
        head = "\n".join(lines[:8])
        cl = re.search(r"Cycle Length:\s*(\d+)", head)
        woi = re.search(r"WOI:\s*(\d+)", "\n".join(lines))
        rows.append((f.stem, lines[1].split(":", 1)[1].strip(), cl.group(1) if cl else "?",
                     int(woi.group(1)) if woi else None))
    return rows


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("patients", nargs="+", type=Path, help="per-patient CARTO folders (e.g. data/clinical/carto/nsha08)")
    ap.add_argument("--dates-dir", type=Path, default=Path("data/clinical/_dates"))
    args = ap.parse_args()
    for pdir in args.patients:
        cars = list(pdir.rglob("*_car.txt"))
        if not cars:
            print(f"\n{pdir.name}: no unpacked CARTO export")
            continue
        export = cars[0].parent
        day = study_day(pdir)
        rel = {k: (day - v).days for k, v in documented_days(args.dates_dir / f"{pdir.name}.json").items()} if day else {}
        rf = rf_window(export)
        print(f"\n{pdir.name}: CARTO study day minus documented day: {rel or 'unknown'}; RF {'found' if rf else 'none'}")
        for stem, name, cl, t in templates(export):
            if rf is None or t is None:
                when, mins = "no timing", ""
            else:
                first, last = rf
                when = "before first RF" if t < first else ("after last RF" if t > last else "during ablation")
                mins = f"({(t - first) / 60000:+.0f} min vs first RF)"
            print(f"  {stem:5s} {name:8s} CL {cl:>5s}  {when} {mins}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
