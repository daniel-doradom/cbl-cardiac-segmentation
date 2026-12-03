"""Validate `vtseg.ecg.measure` on public, annotated 12-lead ECGs from PhysioNet.

- INCART (St Petersburg 12-lead Arrhythmia DB): runs of 4 or more consecutive
  annotated ventricular beats ('V') are the reference VT/NSVT runs; their median
  annotated interval is the reference cycle length.
- PTB-XL: cardiologist labels CLBBB / CRBBB check the bundle-branch call, the
  `heart_axis` label checks the frontal axis, and PACE records check that paced
  rhythms are not reported as VT.

Usage (data downloaded to data/public_ecg, which Git ignores):
    PYTHONPATH=src python scripts/validate_ecg_measure.py data/public_ecg OUT_DIR
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import wfdb

from vtseg.ecg.bspm import TWELVE_LEADS
from vtseg.ecg.measure import measure_leads, spikes_in_array

NAMES = {"I": "I", "II": "II", "III": "III", "AVR": "aVR", "AVL": "aVL", "AVF": "aVF",
         "V1": "V1", "V2": "V2", "V3": "V3", "V4": "V4", "V5": "V5", "V6": "V6"}


def leads_from_record(rec) -> dict[str, np.ndarray]:
    out = {}
    for i, name in enumerate(rec.sig_name):
        key = NAMES.get(name.upper().replace("-", ""))
        if key:
            out[key] = rec.p_signal[:, i]
    missing = [k for k in TWELVE_LEADS if k not in out]
    if missing:
        raise ValueError(f"missing leads {missing}")
    return out


def incart(root: Path) -> pd.DataFrame:
    rows = []
    for hea in sorted((root / "incartdb").glob("I*.hea")):
        rec_name = str(hea.with_suffix(""))
        ann = wfdb.rdann(rec_name, "atr")
        fs = float(wfdb.rdheader(rec_name).fs)
        sym, samp = np.array(ann.symbol), np.array(ann.sample)
        i = 0
        while i < len(sym):
            if sym[i] != "V":
                i += 1
                continue
            j = i
            while j + 1 < len(sym) and sym[j + 1] == "V":
                j += 1
            n_beats = j - i + 1
            if n_beats >= 4:
                ref_cl = float(np.median(np.diff(samp[i:j + 1])) / fs * 1000)
                t0, t1 = samp[i] / fs, samp[j] / fs
                w0 = max(0.0, t0 - 4.0)
                w1 = max(t1 + 4.0, w0 + 10.0)
                rec = wfdb.rdrecord(rec_name, sampfrom=int(w0 * fs), sampto=int(w1 * fs))
                leads = leads_from_record(rec)
                r = measure_leads(leads, fs, name=f"{hea.stem}@{t0:.1f}s")
                found = r.get("vt_run_found", False)
                overlap = found and r["run_start_s"] + w0 <= t1 and r["run_end_s"] + w0 >= t0
                rows.append({
                    "record": hea.stem, "start_s": round(t0, 1), "ref_beats": n_beats,
                    "ref_cl_ms": round(ref_cl), "ref_fast": ref_cl < 650,
                    "found": bool(found), "overlaps_ref": bool(overlap),
                    "cl_ms": r.get("cycle_length_ms"), "run_beats": r.get("run_beats"),
                    "quality": r.get("signal_quality"),
                })
            i = j + 1
    return pd.DataFrame(rows)


# PTB-XL axis labels follow the German "Lagetyp" scheme.
LAGETYP = {"ALAD": (-90, -30), "LAD": (-30, 30), "MID": (30, 90), "RAD": (90, 120), "ARAD": (120, 210)}
# The clinically used split: left (< -30), normal (-30 to +90), right (> +90).
BROAD = {"ALAD": "left", "LAD": "normal", "MID": "normal", "RAD": "right", "ARAD": "right"}


def in_lagetyp(angle: float, label: str, tol: float = 15.0) -> bool:
    lo, hi = LAGETYP[label]
    a = (angle - lo) % 360 + lo
    return lo - tol <= a <= hi + tol


def broad_class(angle: float | None) -> str | None:
    if angle is None:
        return None
    if -30 <= angle <= 90:
        return "normal"
    if -90 <= angle < -30:
        return "left"
    if angle > 90 or angle < -150:
        return "right"
    return "extreme"


def ptbxl(root: Path) -> pd.DataFrame:
    base = root / "ptbxl"
    sub = pd.read_csv(base / "subset.csv")
    rows = []
    for row in sub.itertuples():
        rec = wfdb.rdrecord(str(base / row.file))
        fs = float(rec.fs)
        leads = leads_from_record(rec)
        stack = np.column_stack([leads[k] for k in TWELVE_LEADS])
        spikes = spikes_in_array(stack, fs) / fs
        vt = measure_leads(leads, fs, pacing_spikes_s=spikes, name=str(row.ecg_id))
        slow = measure_leads(leads, fs, pacing_spikes_s=spikes, name=str(row.ecg_id),
                             max_rr_ms=2000)
        rows.append({
            "ecg_id": row.ecg_id, "group": row.group, "heart_axis": row.heart_axis,
            "vt_run_found": bool(vt.get("vt_run_found")), "pacing_spikes": len(spikes),
            "morphology": slow.get("morphology"), "axis_deg": slow.get("frontal_axis_deg_unreliable"),
            "axis_broad": broad_class(slow.get("frontal_axis_deg_unreliable")),
            "qrs_window_ms": slow.get("qrs_window_ms"), "rhythm_found": bool(slow.get("vt_run_found")),
        })
    return pd.DataFrame(rows)


def summarise(inc: pd.DataFrame, ptb: pd.DataFrame) -> dict:
    out: dict = {}
    fast = inc[inc.ref_fast]
    hit = fast[fast.overlaps_ref]
    err = (hit.cl_ms - hit.ref_cl_ms).abs()
    out["incart"] = {
        "reference_runs_4plus_V_beats": int(len(inc)),
        "fast_runs_ref_cl_under_650ms": int(len(fast)),
        "fast_runs_found_overlapping": int(len(hit)),
        "detection_rate": round(len(hit) / max(1, len(fast)), 3),
        "cl_abs_error_ms_median": float(err.median()) if len(err) else None,
        "cl_abs_error_ms_p90": float(err.quantile(0.9)) if len(err) else None,
        "within_10ms": round(float((err <= 10).mean()), 3) if len(err) else None,
        "within_20ms": round(float((err <= 20).mean()), 3) if len(err) else None,
        "runs_by_length": {
            "4-7 beats": int((fast.ref_beats < 8).sum()),
            "8+ beats": int((fast.ref_beats >= 8).sum()),
        },
        "detection_rate_8plus_beats": round(
            len(hit[hit.ref_beats >= 8]) / max(1, int((fast.ref_beats >= 8).sum())), 3),
    }
    bbb = ptb[ptb.group.isin(["CLBBB", "CRBBB"]) & ptb.morphology.notna()]
    want = bbb.group.map({"CLBBB": "LBBB-like", "CRBBB": "RBBB-like"})
    out["ptbxl_bundle_branch"] = {
        g: {"n": int((bbb.group == g).sum()),
            "correct": int(((bbb.group == g) & (bbb.morphology == want)).sum())}
        for g in ["CLBBB", "CRBBB"]}
    for g in out["ptbxl_bundle_branch"].values():
        g["accuracy"] = round(g["correct"] / max(1, g["n"]), 3)
    ax = ptb[ptb.heart_axis.isin(list(LAGETYP)) & ptb.axis_deg.notna()].copy()
    ax["lagetyp_ok"] = [in_lagetyp(a, l) for a, l in zip(ax.axis_deg, ax.heart_axis)]
    ax["broad_ok"] = ax.heart_axis.map(BROAD) == ax.axis_broad
    out["ptbxl_axis"] = {
        lab: {"n": int((ax.heart_axis == lab).sum()),
              "within_label_range_15deg": int(ax[ax.heart_axis == lab].lagetyp_ok.sum()),
              "same_broad_class": int(ax[ax.heart_axis == lab].broad_ok.sum())}
        for lab in LAGETYP}
    out["ptbxl_axis"]["overall_within_label_range_15deg"] = round(float(ax.lagetyp_ok.mean()), 3)
    out["ptbxl_axis"]["overall_same_broad_class"] = round(float(ax.broad_ok.mean()), 3)
    pace = ptb[ptb.group == "PACE"]
    nonpace = ptb[ptb.group != "PACE"]
    out["ptbxl_pacing"] = {
        "paced_records": int(len(pace)),
        "paced_with_spikes_detected": int((pace.pacing_spikes > 0).sum()),
        "paced_reported_as_vt": int(pace.vt_run_found.sum()),
        "unpaced_with_false_spikes": int((nonpace.pacing_spikes > 0).sum()),
        "unpaced_reported_as_vt": int(nonpace.vt_run_found.sum()),
        "unpaced_n": int(len(nonpace)),
    }
    return out


def main(argv: list[str]) -> int:
    root, out_dir = Path(argv[1]), Path(argv[2])
    out_dir.mkdir(parents=True, exist_ok=True)
    inc = incart(root)
    inc.to_csv(out_dir / "incart_runs.csv", index=False)
    ptb = ptbxl(root)
    ptb.to_csv(out_dir / "ptbxl_records.csv", index=False)
    summary = summarise(inc, ptb)
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
