"""Measure a VT episode in a BSPM recording: cycle length, duration, morphology.

Beats preceded by a pacing stimulus (drive trains, ATP) are excluded.

The measurement is deliberately simple and transparent, meant to be checked by
a person against the 12-lead picture it saves:

1. Derive the 12 standard leads, downsample to ``FS_OUT`` and band-pass 1-40 Hz.
2. Flag dead or disconnected leads (flat, or with excursions far beyond ECG).
3. Detect beats on the summed slope of the good leads and drop doubled
   detections closer than 60 % of the median interval.
4. Take the longest run of fast, regular beats (interval under ``MAX_VT_RR_MS``
   and within 15 % of the local median) as the VT episode.
5. Average the beats of that run and read the bundle-branch pattern from the
   net QRS area in V1 (positive: RBBB-like, negative: LBBB-like). A frontal
   axis from leads I and aVF is kept only as ``frontal_axis_deg_unreliable``:
   on public ECGs it gave the right left/normal/right class only ~72 % of the
   time, and on BSPM vests the "limb" electrodes sit on the torso, so it is
   not reported.

A recording file holds at most a window of the episode: "spans whole file"
means the run fills the file, so the VT may have lasted longer than measured.
"""

from __future__ import annotations

import math
from fractions import Fraction
from pathlib import Path
from typing import Any

import numpy as np
from scipy.signal import butter, find_peaks, resample_poly, sosfiltfilt

from vtseg.ecg.bspm import ELECTRODES, TWELVE_LEADS, electrode_channel, read_channels, read_header, twelve_lead

FS_OUT = 1024.0
MAX_VT_RR_MS = 650.0
CHUNK_S = 30.0


def load_twelve_lead(path: str | Path) -> tuple[Any, dict[str, np.ndarray]]:
    """12-lead at FS_OUT, read in chunks so long recordings stay small in memory."""
    header = read_header(path)
    factor = int(round(header.sampling_hz / FS_OUT))
    parts: dict[str, list[np.ndarray]] = {k: [] for k in TWELVE_LEADS}
    start = 0.0
    while start < header.duration_s:
        _, leads = twelve_lead(path, start, CHUNK_S)
        for k in TWELVE_LEADS:
            sig = leads[k]
            parts[k].append(resample_poly(sig, 1, factor) if factor > 1 else sig)
        start += CHUNK_S
    return header, {k: (np.concatenate(v) if v else np.zeros(0)) for k, v in parts.items()}


def _bandpass(x: np.ndarray, fs: float) -> np.ndarray:
    sos = butter(2, [1.0, 40.0], btype="band", fs=fs, output="sos")
    return sosfiltfilt(sos, x - np.median(x)) if len(x) > 50 else x * 0


def bad_leads(filtered: dict[str, np.ndarray], fs: float) -> list[str]:
    """Leads that are flat or swing far beyond ECG amplitudes.

    The first and last second are ignored: electrodes often settle at the start
    of a recording, and the filter rings at both ends.
    """
    bad = []
    edge = int(fs)
    for k in TWELVE_LEADS:
        f = filtered[k][edge:-edge] if len(filtered[k]) > 4 * edge else filtered[k]
        if len(f) == 0:
            bad.append(k)
            continue
        spread = float(np.percentile(f, 99.5) - np.percentile(f, 0.5))
        if spread < 0.02 or spread > 15.0:
            bad.append(k)
    return bad


def detect_beats(filtered: dict[str, np.ndarray], good: list[str], fs: float) -> np.ndarray:
    if not good:
        return np.zeros(0, dtype=int)
    slope = sum(np.abs(np.gradient(filtered[k])) / (np.std(filtered[k]) + 1e-9) for k in good)
    win = max(1, int(0.06 * fs))
    energy = np.convolve(slope, np.ones(win) / win, mode="same")
    base = np.median(energy)
    peaks, _ = find_peaks(energy, distance=int(0.2 * fs),
                          prominence=0.35 * (np.percentile(energy, 98) - base))
    if len(peaks) > 3:
        rr = np.diff(peaks)
        med = np.median(rr)
        keep = [peaks[0]]
        for p in peaks[1:]:
            if p - keep[-1] < 0.6 * med:
                if energy[p] > energy[keep[-1]]:
                    keep[-1] = p
            else:
                keep.append(p)
        peaks = np.array(keep)
    return peaks


def spikes_in_array(x: np.ndarray, fs: float, min_leads: int = 3) -> np.ndarray:
    """Sample indices of pacing stimuli in a (samples, leads) array in mV.

    A stimulus is a peak a few milliseconds wide, so it stands far out from the
    signal 4 ms before and after it; a QRS changes smoothly over that span. The
    test therefore holds at 500 Hz (public 12-lead ECGs) as well as at 8192 Hz
    (BSPM recordings).
    """
    x = np.asarray(x, dtype=np.float64)
    w = max(1, int(round(0.004 * fs)))
    if len(x) < 2 * w + 2:
        return np.zeros(0, dtype=int)
    dev = np.abs(x[w:-w] - 0.5 * (x[:-2 * w] + x[2 * w:]))
    mad = np.median(dev, axis=0) + 1e-6
    hits = ((dev > 30 * mad) & (dev > 0.5)).sum(axis=1) >= min(min_leads, x.shape[1])
    idx = np.flatnonzero(hits) + w
    if not len(idx):
        return idx
    groups = np.split(idx, np.flatnonzero(np.diff(idx) > int(0.01 * fs)) + 1)
    return np.array([g[np.argmax(dev[g - w].max(axis=1))] for g in groups])


def detect_pacing_spikes(path: str | Path) -> np.ndarray:
    """Times (s) of pacing stimuli in a BSPM recording, at its full sampling rate."""
    header = read_header(path)
    channels = [electrode_channel(e) for e in ELECTRODES.values()]
    fs = header.sampling_hz
    times: list[float] = []
    start = 0.0
    while start < header.duration_s:
        _, x = read_channels(path, channels, start, CHUNK_S)
        times.extend(start + i / fs for i in spikes_in_array(x, fs))
        start += CHUNK_S
    return np.array(times)


def longest_regular_run(peaks: np.ndarray, fs: float, paced: np.ndarray | None = None,
                        max_rr_ms: float = MAX_VT_RR_MS) -> tuple[int, int]:
    """Index range [a, b] of beats in the longest fast regular unpaced run (b inclusive)."""
    if len(peaks) < 4:
        return 0, -1
    if paced is None:
        paced = np.zeros(len(peaks), dtype=bool)
    rr = np.diff(peaks) / fs * 1000.0
    ok = np.zeros(len(rr), dtype=bool)
    for i in range(len(rr)):
        local = np.median(rr[max(0, i - 3):i + 4])
        ok[i] = (rr[i] < max_rr_ms and abs(rr[i] - local) <= 0.15 * local
                 and not paced[i] and not paced[i + 1])
    best = (0, -1)
    i = 0
    while i < len(ok):
        if ok[i]:
            j = i
            while j + 1 < len(ok) and ok[j + 1]:
                j += 1
            if j - i > best[1] - best[0]:
                best = (i, j)
            i = j + 1
        else:
            i += 1
    return best[0], best[1] + 1


def qrs_window(template: dict[str, np.ndarray], good: list[str], centre: int,
               cl_ms: float, fs: float) -> slice:
    """QRS samples of the averaged beat: where the spatial slope exceeds 15 % of its peak.

    Searched within +-150 ms of the detection point, and never wider than 45 % of
    the cycle length, so a fast VT's next beat is not included.
    """
    half = int(min(0.15, 0.45 * cl_ms / 1000.0) * fs)
    lo, hi = max(0, centre - half), min(len(next(iter(template.values()))), centre + half)
    if not good:
        return slice(lo, hi)
    sv = np.sqrt(sum(np.gradient(template[k])[lo:hi] ** 2 for k in good))
    above = np.flatnonzero(sv > 0.15 * sv.max())
    if len(above) < 2:
        return slice(lo, hi)
    return slice(lo + int(above[0]), lo + int(above[-1]) + 1)


def measure(path: str | Path) -> dict[str, Any]:
    """Measure a Halifax BSPM recording (see module docstring)."""
    header, raw = load_twelve_lead(path)
    result = measure_leads(raw, FS_OUT, pacing_spikes_s=detect_pacing_spikes(path),
                           name=Path(path).name)
    result["sampling_hz_original"] = header.sampling_hz
    return result


def measure_leads(
    leads: dict[str, np.ndarray],
    fs_in: float,
    pacing_spikes_s: np.ndarray | None = None,
    name: str = "",
    max_rr_ms: float = MAX_VT_RR_MS,
) -> dict[str, Any]:
    """Measure 12-lead signals (mV) sampled at ``fs_in``; used for BSPM and public ECGs.

    ``max_rr_ms`` sets the slowest interval accepted in the run (650 ms for VT;
    raise it to read morphology and axis from slower rhythms).
    """
    fs = FS_OUT
    if fs_in != fs:
        frac = Fraction(fs / fs_in).limit_denominator(1000)
        raw = {k: resample_poly(np.asarray(v, dtype=np.float64), frac.numerator, frac.denominator)
               for k, v in leads.items()}
    else:
        raw = {k: np.asarray(v, dtype=np.float64) for k, v in leads.items()}
    filt = {k: _bandpass(v, fs) for k, v in raw.items()}
    bad = bad_leads(filt, fs)
    good = [k for k in TWELVE_LEADS if k not in bad]
    n = len(next(iter(filt.values())))
    edge = int(fs) if n > 4 * int(fs) else 0
    trimmed = {k: v[edge:n - edge] for k, v in filt.items()}
    peaks = detect_beats(trimmed, good, fs) + edge
    spikes = np.asarray(pacing_spikes_s if pacing_spikes_s is not None else [], dtype=float)
    beat_t = peaks / fs
    paced = np.array([bool(np.any((spikes > t - 0.12) & (spikes < t + 0.02))) for t in beat_t],
                     dtype=bool)
    out: dict[str, Any] = {
        "file": name,
        "duration_s": round(n / fs, 2),
        "bad_leads": bad,
        "beats_detected": int(len(peaks)),
        "pacing_spikes": int(len(spikes)),
        "paced_beats": int(paced.sum()),
    }
    if len(bad) >= 9:
        out.update({"vt_run_found": False, "signal_quality": "unusable",
                    "note": "most 12-lead electrodes carry no ECG"})
        out["_plot"] = {"filtered": filt, "peaks": peaks, "run": None, "template": None}
        return out
    a, b = longest_regular_run(peaks, fs, paced, max_rr_ms)
    if b - a < 3:
        out.update({"vt_run_found": False, "note": "no fast regular unpaced run of 4 or more beats"})
        out["_plot"] = {"filtered": filt, "peaks": peaks, "run": None, "template": None}
        return out
    run = peaks[a:b + 1]
    rr = np.diff(run) / fs * 1000.0
    t0, t1 = run[0] / fs, run[-1] / fs
    pre, post = int(0.25 * fs), int(0.35 * fs)
    idx = [p for p in run if p - pre >= 0 and p + post < n]
    template = {k: np.mean([filt[k][p - pre:p + post] for p in idx], axis=0) for k in TWELVE_LEADS}
    qrs = qrs_window(template, good, pre, float(np.median(rr)), fs)
    lead_in = slice(max(0, qrs.start - int(0.03 * fs)), qrs.start + 1)
    baseline = {k: float(np.mean(template[k][lead_in])) for k in TWELVE_LEADS}
    # net QRS area (mV*ms) above the isoelectric level just before the QRS
    area = {k: float(np.sum(template[k][qrs] - baseline[k]) / fs * 1000.0) for k in TWELVE_LEADS}
    morph = None
    if "V1" in good:
        v1 = template["V1"][qrs] - np.median(template["V1"])
        morph = "RBBB-like" if v1.max() > -v1.min() else "LBBB-like"
    axis = None
    if "I" in good and "aVF" in good:
        axis = int(round(math.degrees(math.atan2(area["aVF"], area["I"]))))
    resid = []
    for k in good:
        tpl = template[k]
        beats = np.array([filt[k][p - pre:p + post] for p in idx])
        resid.append(np.sqrt(np.mean((beats - tpl) ** 2)) / (np.sqrt(np.mean(tpl ** 2)) + 1e-9))
    noise = float(np.median(resid)) if resid else float("nan")
    quality = "good" if noise < 0.3 else ("usable" if noise < 0.6 else "poor")
    out.update({
        "vt_run_found": True,
        "run_start_s": round(t0, 2),
        "run_end_s": round(t1, 2),
        "run_duration_s": round(t1 - t0, 2),
        "run_beats": int(len(run)),
        "spans_whole_file": bool(t0 < 1.0 and t1 > n / fs - 1.0),
        "cycle_length_ms": int(round(float(np.median(rr)))),
        "cycle_length_iqr_ms": [int(round(float(np.percentile(rr, 25)))),
                                int(round(float(np.percentile(rr, 75))))],
        "morphology": morph,
        "frontal_axis_deg_unreliable": axis,
        "qrs_window_ms": int(round((qrs.stop - qrs.start) / fs * 1000.0)),
        "beat_to_beat_variation": round(noise, 2),
        "signal_quality": quality,
        "qrs_net_area_mv_ms": {k: round(v, 2) for k, v in area.items()},
    })
    out["_plot"] = {"filtered": filt, "peaks": peaks, "run": (t0, t1), "template": template}
    return out


def save_plot(result: dict[str, Any], png: str | Path, strip_s: float = 6.0) -> bool:
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
    except ImportError:
        return False
    p = result["_plot"]
    filt, fs = p["filtered"], FS_OUT
    n = len(next(iter(filt.values())))
    mid = (p["run"][0] + p["run"][1]) / 2 if p["run"] else n / fs / 2
    a = max(0, int((mid - strip_s / 2) * fs))
    b = min(n, a + int(strip_s * fs))
    t = np.arange(a, b) / fs
    fig, axes = plt.subplots(12, 2, figsize=(14, 14), gridspec_kw={"width_ratios": [4, 1]})
    for i, k in enumerate(TWELVE_LEADS):
        ax = axes[i, 0]
        ax.plot(t, filt[k][a:b], lw=0.6, color="0.6" if k in result["bad_leads"] else "k")
        for pk in p["peaks"]:
            if a <= pk < b:
                ax.axvline(pk / fs, color="tab:red", lw=0.3)
        ax.set_ylabel(k + (" (bad)" if k in result["bad_leads"] else ""), rotation=0, labelpad=25)
        if p["template"] is not None:
            axes[i, 1].plot(p["template"][k], lw=0.8)
        axes[i, 1].set_xticks([])
    axes[-1, 0].set_xlabel("seconds")
    title = result["file"]
    if result.get("vt_run_found"):
        title += (f" | CL {result['cycle_length_ms']} ms | {result['morphology']} | "
                  f"run {result['run_duration_s']} s"
                  f"{' (fills file)' if result['spans_whole_file'] else ''} | {result['signal_quality']}")
    else:
        title += " | no VT run found"
    fig.suptitle(title)
    fig.tight_layout()
    fig.savefig(png, dpi=70)
    plt.close(fig)
    return True
