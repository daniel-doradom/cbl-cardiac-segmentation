"""List every fast, regular, unpaced run (>= MIN_BEATS beats) in BSPM recordings.

Same rules as vtseg.ecg.measure.longest_regular_run, but reports all runs, not just the
longest, and measures each run of >= 8 beats (CL, BBB pattern, quality) on a window around it.
Usage: PYTHONPATH=src python scripts/scan_ecg_runs.py OUT.tsv FILE.dat ...
"""
import sys
from pathlib import Path

import numpy as np

from vtseg.ecg.measure import (FS_OUT, MAX_VT_RR_MS, _bandpass, bad_leads, detect_beats,
                               detect_pacing_spikes, load_twelve_lead, measure_leads)
from vtseg.ecg.bspm import TWELVE_LEADS

MIN_BEATS = 6


def runs(peaks, fs, paced):
    rr = np.diff(peaks) / fs * 1000.0
    ok = np.zeros(len(rr), dtype=bool)
    for i in range(len(rr)):
        local = np.median(rr[max(0, i - 3):i + 4])
        ok[i] = (rr[i] < MAX_VT_RR_MS and abs(rr[i] - local) <= 0.15 * local
                 and not paced[i] and not paced[i + 1])
    out, i = [], 0
    while i < len(ok):
        if ok[i]:
            j = i
            while j + 1 < len(ok) and ok[j + 1]:
                j += 1
            if j - i + 2 >= MIN_BEATS:
                out.append((i, j + 1, float(np.median(rr[i:j + 1]))))
            i = j + 1
        else:
            i += 1
    return out


def main(argv):
    out_tsv = Path(argv[1])
    lines = ["file\tduration_s\tbad_leads\tpacing_spikes\trun_start_s\trun_end_s\tbeats\tcl_ms\tmorphology\tquality"]
    for f in argv[2:]:
        header, leads = load_twelve_lead(f)
        raw = {k: v.astype(np.float64) for k, v in leads.items()}  # already at FS_OUT
        fs = FS_OUT
        filt = {k: _bandpass(v, fs) for k, v in raw.items()}
        bad = bad_leads(filt, fs)
        good = [k for k in TWELVE_LEADS if k not in bad]
        n = len(next(iter(filt.values())))
        dur = n / fs
        name = Path(f).parent.name + "/" + Path(f).name
        if len(good) <= 3:
            lines.append(f"{name}\t{dur:.0f}\t{len(bad)}\t\t\t\t\t\t\tunusable")
            print(name, "unusable", flush=True)
            continue
        peaks = detect_beats(filt, good, fs)
        spikes = detect_pacing_spikes(f)
        bt = peaks / fs
        paced = np.array([bool(np.any((spikes > t - 0.12) & (spikes < t + 0.02))) for t in bt], dtype=bool)
        rs = runs(peaks, fs, paced)
        if not rs:
            lines.append(f"{name}\t{dur:.0f}\t{len(bad)}\t{len(spikes)}\t\t\t0\t\t\tno run")
        for a, b, cl in rs:
            t0, t1 = peaks[a] / fs, peaks[b] / fs
            morph = qual = ""
            if b - a + 1 >= 8:
                w0, w1 = max(0, int((t0 - 2) * fs)), min(n, int((t1 + 2) * fs))
                r = measure_leads({k: raw[k][w0:w1] for k in TWELVE_LEADS}, fs,
                                  pacing_spikes_s=spikes - w0 / fs, name=name)
                morph, qual = r.get("morphology") or "", r.get("signal_quality") or ""
            lines.append(f"{name}\t{dur:.0f}\t{len(bad)}\t{len(spikes)}\t{t0:.1f}\t{t1:.1f}\t{b - a + 1}\t{cl:.0f}\t{morph}\t{qual}")
        print(name, f"{dur:.0f}s", len(rs), "runs", flush=True)
        out_tsv.write_text("\n".join(lines) + "\n")
    out_tsv.write_text("\n".join(lines) + "\n")


if __name__ == "__main__":
    main(sys.argv)
