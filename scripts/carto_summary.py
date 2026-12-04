"""Summarise one CARTO 3 text export: maps, main map voltage/LAT, rhythm during mapping,
VisiTag ablation sites, PaSo VT templates (with timing: before the first RF burn, during
ablation, after the last burn) and pace maps (12-lead correlation with each VT template).
Pace-map positions are not exported; an experimental exit estimate places a pace map at the
map point recorded within 3 s of it (tested on NSHA2: one of two VTs fit the report, so treat
it as unvalidated). Writes carto_summary.json + a figure.
Usage: python -I scripts/carto_summary.py EXPORT_ROOT OUT_DIR [--map NAME] [--site-map NAME ...]
(EXPORT_ROOT = folder holding *_car.txt, searched recursively if deeper. The main map is the
one with the most points unless --map names it, e.g. --map "1-LV NSR". Always name it: the
largest map can be a VT activation map, not the substrate map. --site-map adds maps (e.g. the
RV map) used to look up the voltage at ablation sites.)

Definitions (after an independent audit of all 11 readable exports, 2026-12):
- RF on time: VisiTag AblationData samples with power > 5 W, integrated within each session
  (gaps > 0.5 s not counted). The VisiTag tag time (sum of Sites.txt DurationTime) is a
  different quantity and is reported separately.
- Site voltage: bipolar voltage of the nearest point of the main map (plus --site-map maps)
  within 5 mm; sites farther away are counted as unresolved.
- Rhythm: R-R interval of evenly spaced point ECGs (12-lead QRS energy, >= 2 beats per strip).
- Pace-map matches: CARTO's own PM-IS score (PMISCorrelations.txt "System Average") >= 0.8;
  our sliding Pearson correlation is kept as a second, different score.
- PaSo strips whose fixed-width ECG rows cannot be split unambiguously are flagged as
  truncated, and templates outside the readable part are skipped (never counted as 0 matches).
- Wall labels need a pulmonary-artery mesh named exactly "PA" (not a papillary "PAP" mesh)
  and are a rough, unvalidated heuristic.
"""
import json, re, sys
from collections import Counter
from pathlib import Path
import numpy as np
from scipy.signal import find_peaks, butter, sosfiltfilt

import argparse
_ap = argparse.ArgumentParser()
_ap.add_argument("root", type=Path)
_ap.add_argument("out", type=Path)
_ap.add_argument("--map", dest="main_map", default=None)
_ap.add_argument("--site-map", dest="site_maps", action="append", default=[])
_args = _ap.parse_args()
root, out = _args.root, _args.out
cars = list(root.rglob("*_car.txt"))
if not cars:
    sys.exit(f"no *_car.txt under {root}")
src = cars[0].parent
out.mkdir(parents=True, exist_ok=True)


def read_mesh(p):
    sec, V, T = None, [], []
    for l in p.read_text(errors="replace").splitlines():
        if l.startswith("["):
            sec = l.strip(); continue
        if "=" not in l or l.startswith(";"):
            continue
        k, v = l.split("=", 1)
        if not k.strip().isdigit():
            continue
        f = v.split()
        if sec == "[VerticesSection]":
            V.append([float(x) for x in f[:3]])
        elif sec == "[TrianglesSection]":
            T.append([int(x) for x in f[:3]])
    return np.array(V), np.array(T, dtype=int)


def read_car(p):
    rows = [l.split("\t") for l in p.read_text(errors="replace").splitlines()[1:] if l.startswith("P")]
    if not rows:
        return None
    a = np.array([[float(r[i]) for i in (2, 4, 5, 6, 10, 11, 12)] for r in rows])
    return {"xyz": a[:, 1:4], "uni": a[:, 4], "bip": a[:, 5], "lat": a[:, 6]}


summary = {"export_dir": str(src.relative_to(root.parent)) if root.parent in src.parents else src.name}
ver = src / "Version.txt"
if ver.exists():
    m = re.search(r"Version:\s*(\S+)", ver.read_text(errors="replace"))
    summary["carto_version"] = m.group(1) if m else None
meshes = {p.stem: read_mesh(p) for p in sorted(src.glob("*.mesh"))}
maps = {}
for c in sorted(src.glob("*_car.txt")):
    name = c.name[:-8]
    d = read_car(c)
    maps[name] = {"points": 0 if d is None else len(d["bip"]), "mesh": name in meshes}
summary["maps"] = maps
if _args.main_map:
    if _args.main_map not in maps:
        sys.exit(f"map {_args.main_map!r} not found; maps: {sorted(maps)}")
    main = _args.main_map
else:
    main = max(maps, key=lambda k: maps[k]["points"])
    print(f"WARNING: no --map given; using the largest map {main!r}. Check it is a substrate "
          "map, not an activation map recorded during VT.", file=sys.stderr)
for m in _args.site_maps:
    if m not in maps or not maps[m]["points"]:
        sys.exit(f"--site-map {m!r} not found or empty; maps: {sorted(maps)}")
summary["main_map_chosen_by"] = "--map" if _args.main_map else "largest map (unchecked)"
car = read_car(src / f"{main}_car.txt")
bip, uni, lat = car["bip"], car["uni"], car["lat"]
summary["main_map"] = {
    "name": main, "points": int(len(bip)),
    "bipolar_mV": {"median": round(float(np.median(bip)), 2), "dense_scar_lt_0.5": int((bip < 0.5).sum()),
                   "border_0.5_1.5": int(((bip >= 0.5) & (bip < 1.5)).sum()), "normal_ge_1.5": int((bip >= 1.5).sum())},
    "unipolar_mV_median": round(float(np.median(uni)), 2),
    "points_with_LAT": int((lat > -9999).sum()),
}

# rhythm during mapping: R-R interval in evenly spaced point ECGs (2.5-s 12-lead strips).
# The old version needed >= 3 peaks per strip in lead II, so slow rhythms (2 beats per strip)
# were thrown out and only fast or extra beats were measured.
LEAD12 = ["I", "II", "III", "aVR", "aVL", "aVF", "V1", "V2", "V3", "V4", "V5", "V6"]
cls = []
sos = butter(2, [5, 30], btype="band", fs=1000, output="sos")
ecgs = sorted(src.glob(f"{main}_P*_ECG_Export.txt"),
              key=lambda f: int(m.group(1)) if (m := re.search(r"_P(\d+)_ECG_Export", f.name)) else 0)
if len(ecgs) > 60:
    ecgs = [ecgs[i] for i in np.unique(np.linspace(0, len(ecgs) - 1, 60).astype(int))]
for f in ecgs:
    L = f.read_text(errors="replace").splitlines()
    if len(L) < 5:
        continue
    hdr = [h.split("(")[0] for h in re.split(r"\s{2,}", L[3].strip())]
    idx = [hdr.index(k) for k in LEAD12 if k in hdr]
    if len(idx) < 6:
        continue
    try:
        x = np.array([[float(v) for v in l.split()] for l in L[4:] if l.strip()])[:, idx]
    except Exception:
        continue
    if len(x) < 1000:
        continue
    e = np.abs(np.diff(sosfiltfilt(sos, x, axis=0), axis=0)).sum(1)
    pk, _ = find_peaks(e, height=0.5 * e.max(), distance=300)
    if len(pk) >= 2:
        cls.append(float(np.median(np.diff(pk))))
cls = np.array(cls)
summary["rhythm_during_main_map"] = (
    {"strips_sampled": len(ecgs), "strips_measured": int(len(cls)), "cl_ms_median": float(np.median(cls)),
     "cl_ms_p10_p90": np.percentile(cls, [10, 90]).round(0).tolist(),
     "fraction_cl_lt_600": round(float((cls < 600).mean()), 2),
     "method": "median R-R of 12-lead QRS energy per strip (>= 2 beats); strips are 2.5 s, so CL > ~2 s is missed"}
    if len(cls) else None)

# anatomical frame (only if landmarks exist): aortic valve, apex, RV, PA
def mesh_token(name):
    """Map name without its leading number: '9-PA' -> 'PA', '4-PAP AL' -> 'PAP AL'."""
    return re.sub(r"^\d+[-_ ]*", "", name).strip().upper()


def find_mesh(*keys):
    """First non-empty mesh whose name (number stripped) is one of keys or starts with key + ' '.
    Substring matching picked papillary meshes ('PAP AL') as the pulmonary artery."""
    for want in keys:
        for k, v in meshes.items():
            t = mesh_token(k)
            if (t == want or t.startswith(want + " ")) and len(v[0]):
                return v[0]
    return None

frame = None
LV = meshes[main][0] if main in meshes else car["xyz"]
ao, rvm, pa = find_mesh("NCC", "RCC", "LCC", "AORTA", "AO"), find_mesh("RV"), find_mesh("PA")
if ao is not None and rvm is not None and pa is not None:
    aoc = ao.mean(0)
    apex = LV[np.linalg.norm(LV - aoc, axis=1).argmax()]
    ax = (apex - aoc) / np.linalg.norm(apex - aoc)
    sep = rvm.mean(0) - LV.mean(0); sep = sep - sep.dot(ax) * ax; sep /= np.linalg.norm(sep)
    ant = pa.mean(0) - LV.mean(0); ant = ant - ant.dot(ax) * ax - ant.dot(sep) * sep; ant /= np.linalg.norm(ant)
    frame = (aoc, apex, ax, sep, ant)


def label(p):
    aoc, apex, ax, sep, ant = frame
    t = (p - aoc).dot(ax) / np.linalg.norm(apex - aoc)
    lvl = "basal" if t < 0.4 else ("mid" if t < 0.7 else "apical")
    r = p - LV.mean(0); r = r - r.dot(ax) * ax
    ang = np.degrees(np.arctan2(r.dot(ant), r.dot(sep)))
    wall = ("septal" if -45 <= ang < 45 else "anterior" if 45 <= ang < 135 else
            "inferior" if -135 <= ang < -45 else "lateral")
    return f"{lvl} {wall}"

summary["region_labels"] = ("rough, unvalidated frame from aortic valve, apex, RV and PA meshes" if frame
                           else "not available (no aortic, RV and PA landmark meshes)")

# VisiTag ablation sites
RF_ON_WATTS = 5.0       # VisiTag power above this = RF on
SITE_MAX_MM = 5.0       # a site gets a voltage only from a map point this close
RF_MAX_GAP_MS = 500     # AblationData samples further apart than this are not integrated


def rf_on_seconds():
    """Seconds with power > RF_ON_WATTS in VisiTag AblationData.txt, integrated per session and
    channel (sample spacing ~100 ms; gaps > RF_MAX_GAP_MS are not counted)."""
    f = src / "VisiTagExport" / "AblationData.txt"
    if not f.exists():
        return None
    L = [l.split() for l in f.read_text(errors="replace").splitlines() if l.strip()]
    col = {h: i for i, h in enumerate(L[0])}
    if not {"TimeStamp", "Session", "Power"} <= set(col):
        return None
    ch = col.get("ChannelID")
    rows = []
    for r in L[1:]:
        try:
            rows.append((r[col["Session"]], r[ch] if ch is not None else "0", int(float(r[col["TimeStamp"]])), float(r[col["Power"]])))
        except (ValueError, IndexError):
            pass
    rows = sorted(set(rows))           # drop duplicated samples
    tot = 0.0
    for (s0, c0, t0, p0), (s1, c1, t1, _) in zip(rows, rows[1:]):
        if s0 == s1 and c0 == c1 and p0 > RF_ON_WATTS and 0 < t1 - t0 <= RF_MAX_GAP_MS:
            tot += (t1 - t0) / 1000
    return round(tot)


site_names = [main] + [m for m in _args.site_maps if m != main]
site_pts = [read_car(src / f"{m}_car.txt") for m in site_names]
site_xyz = np.concatenate([d["xyz"] for d in site_pts])
site_bip = np.concatenate([d["bip"] for d in site_pts])
sites_f = src / "VisiTagExport" / "Sites.txt"
S = np.zeros((0, 3))
if sites_f.exists():
    lines = [l.split() for l in sites_f.read_text(errors="replace").splitlines() if l.strip()]
    hdr = lines[0]; col = {h: i for i, h in enumerate(hdr)}
    rows = np.array([[float(x) for x in r] for r in lines[1:]]) if len(lines) > 1 else np.zeros((0, len(hdr)))
    if len(rows):
        S = rows[:, [col["X"], col["Y"], col["Z"]]]
        dur = rows[:, col["DurationTime"]]
        d = np.linalg.norm(site_xyz[None] - S[:, None], axis=2)
        dmin = d.min(1)
        ok = dmin <= SITE_MAX_MM
        sb = np.where(ok, site_bip[d.argmin(1)], np.nan)
        info = {"count": int(len(S)), "rf_on_s": rf_on_seconds(), "visitag_tag_time_s": round(float(dur.sum())),
                "voltage_maps": site_names, "max_distance_mm": SITE_MAX_MM,
                "at_dense_scar_lt_0.5": int((sb < 0.5).sum()), "at_border_0.5_1.5": int(((sb >= 0.5) & (sb < 1.5)).sum()),
                "at_normal_ge_1.5": int((sb >= 1.5).sum()), "unresolved_beyond_max_distance": int((~ok).sum()),
                "median_distance_to_nearest_map_point_mm": round(float(np.median(dmin)), 1)}
        if "AverageForce" in col:
            info["median_force_g"] = round(float(np.median(rows[:, col["AverageForce"]])), 1)
        if frame:
            info["rough_region_counts_unvalidated"] = Counter(label(p) for p in S).most_common()
            if len(S) > 1:
                from scipy.cluster.hierarchy import fcluster, linkage
                cl = fcluster(linkage(S, "single"), 10, "distance")
            else:
                cl = np.array([1])
            cls_ = []
            for c in np.unique(cl):
                i = np.where(cl == c)[0]
                v = sb[i][np.isfinite(sb[i])]
                cls_.append({"sites": int(len(i)), "tag_time_s": round(float(dur[i].sum())), "region_unvalidated": label(S[i].mean(0)),
                             "median_bipolar_mV": round(float(np.median(v)), 2) if len(v) else None})
            info["clusters_10mm"] = sorted(cls_, key=lambda c: -c["sites"])[:8]
        summary["ablation_sites"] = info
    else:
        summary["ablation_sites"] = {"count": 0, "rf_on_s": rf_on_seconds()}
else:
    summary["ablation_sites"] = "no VisiTagExport"

# PaSo templates and pace maps
PM_MATCH = 0.80         # CARTO's own PM-IS correlation threshold (PaSo ConfigurationData)
MAX_GAP_S = 3.0         # a pace map is placed only if a map point was recorded within this many seconds


def rf_window():
    f = src / "VisiTagExport" / "AblationData.txt"
    if not f.exists():
        return None
    t = []
    for l in f.read_text(errors="replace").splitlines()[1:]:
        p = l.split()
        try:
            if len(p) > 5 and float(p[5]) > RF_ON_WATTS:
                t.append(int(float(p[0])))
        except ValueError:
            pass
    return (min(t), max(t)) if t else None


def read_paso(f):
    """Header fields + 12-lead ECG (1 kHz) of a PaSo IS/PM file.

    The ECG columns are fixed-width (5 characters), so a 4-digit negative value runs into its
    neighbour ("-738-1003"); split on the numbers themselves, not on whitespace.
    """
    L = f.read_text(errors="replace").splitlines()
    head = "\n".join(L[:12])
    i = next(k for k, l in enumerate(L) if l.split()[:3] == ["I", "II", "III"])
    rows = []
    body = [l for l in L[i + 1:] if l.strip()]
    for l in body:
        p = re.findall(r"-?\d+(?:\.\d+)?", l)
        if len(p) != 12:      # e.g. a 5-digit positive value fills its column: ambiguous, stop
            break
        rows.append([float(v) for v in p])
    num = lambda pat: (int(m.group(1)) if (m := re.search(pat, head)) else None)
    return {"id": num(r"^ID:\s*(\d+)"), "name": L[1].split(":", 1)[1].strip(), "cl": num(r"Cycle Length:\s*(\d+)"),
            "rows_read": len(rows), "rows_total": len(body), "truncated": len(rows) < len(body),
            "t0": num(r"Timestamp Start:\s*(\d+)"), "interval": num(r"Interval Start:\s*(\d+)"),
            "woi": [int(x) for x in m.groups()] if (m := re.search(r"Current WOI:\s*(\d+)\s+(\d+)", head)) else None,
            "ecg": np.array(rows)}


NOT_VT = re.compile(r"sin|nsr|pac|pvc|esv|pm|stim|rv ?a|lbbb paced|bi?v", re.I)


def vt_like(name, cl):
    """Template that may be VT: named VT (CL <= 700), or CL 200-599 ms with a name that is not
    sinus, pacing or ectopy (e.g. 'ESVb' is excluded). Header CL can be stale: judge edge cases."""
    if cl is None:
        return False
    if re.search(r"vt", name, re.I):
        return 200 <= cl <= 700
    return 200 <= cl < 600 and not NOT_VT.search(name)


def carto_pm_scores():
    """CARTO's own pace-map scores: {(pm_id, is_id): System Average} from PMISCorrelations.txt."""
    f = src / "PaSoExport" / "PMISCorrelations.txt"
    if not f.exists():
        return {}
    out, key = {}, None
    for l in f.read_text(errors="replace").splitlines():
        if m := re.match(r"\s*(\d+) Correlated to (\d+)", l):
            key = (int(m.group(1)), int(m.group(2)))
        elif key and (m := re.match(r"\s*System Average:\s*(-?[\d.]+)", l)):
            out[key] = float(m.group(1)); key = None
    return out


def best_corr(pm_ecg, tmpl):
    """Mean 12-lead Pearson correlation of the template slid along the pace-map strip (max over shifts)."""
    from numpy.lib.stride_tricks import sliding_window_view
    w = len(tmpl)
    if len(pm_ecg) < w or w < 20:
        return None
    tot = None
    for k in range(12):
        win = sliding_window_view(pm_ecg[:, k], w)[::2]
        win = win - win.mean(1, keepdims=True)
        t = tmpl[:, k] - tmpl[:, k].mean()
        den = np.linalg.norm(win, axis=1) * np.linalg.norm(t)
        c = np.where(den > 0, win @ t / np.where(den > 0, den, 1), 0.0)
        tot = c if tot is None else tot + c
    return float((tot / 12).max())


# acquisition time and position of every exported map point (to place pace maps, whose own
# positions are not exported: the catheter is taken at the map point recorded closest in time)
point_times, point_xyz = [], []
for c in src.glob("*_car.txt"):
    d = read_car(c)
    if d is None:
        continue
    ids = [int(l.split("\t")[2]) for l in c.read_text(errors="replace").splitlines()[1:] if l.startswith("P")]
    pos = dict(zip(ids, d["xyz"]))
    for px in src.glob(f"{c.name[:-8]}_P*_Point_Export.xml"):
        head = px.read_text(errors="replace")[:600]
        m, s = re.search(r'Point ID="(\d+)"', head), re.search(r'StartTime="(\d+)"', head)
        if m and s and int(m.group(1)) in pos:
            point_times.append(int(s.group(1))); point_xyz.append(pos[int(m.group(1))])
point_times, point_xyz = np.array(point_times), np.array(point_xyz)

paso = src / "PaSoExport"
if paso.exists():
    rf = rf_window()
    templates = {}
    for f in sorted(paso.glob("IS*.txt"), key=lambda x: int(re.sub(r"\D", "", x.stem) or 0)):
        try:
            r = read_paso(f)
        except StopIteration:
            continue
        when = "no timing"
        if rf and r["woi"]:
            when = ("before first RF" if r["woi"][0] < rf[0] else "after last RF" if r["woi"][0] > rf[1] else "during ablation")
        tmpl = None
        if r["woi"] and r["t0"]:
            a_, b_ = r["woi"][0] - r["t0"], r["woi"][1] - r["t0"]
            tmpl = r["ecg"][a_:b_] if b_ <= len(r["ecg"]) else None
        templates[f.stem] = {"id": r["id"], "name": r["name"], "cl_ms": r["cl"], "timing": when,
                             "seconds_vs_first_rf": round((r["woi"][0] - rf[0]) / 1000, 1) if rf and r["woi"] else None,
                             "vt_like": vt_like(r["name"], r["cl"]),
                             "ecg_rows_read": f"{r['rows_read']}/{r['rows_total']}",
                             "template_readable": tmpl is not None and len(tmpl) > 0, "_tmpl": tmpl}
        if r["truncated"]:
            print(f"WARNING: {f.name}: only {r['rows_read']} of {r['rows_total']} ECG rows readable", file=sys.stderr)
    pms = []
    for f in sorted(paso.glob("PM*.txt"), key=lambda x: int(re.sub(r"\D", "", x.stem) or 0)):
        try:
            r = read_paso(f)
        except StopIteration:
            continue
        t = r["interval"] or r["t0"]
        pos, gap = None, None
        if t is not None and len(point_times):
            j = int(np.abs(point_times - t).argmin())
            pos, gap = point_xyz[j], abs(point_times[j] - t) / 1000
        corrs = {k: best_corr(r["ecg"], v["_tmpl"]) for k, v in templates.items()
                 if v["vt_like"] and v["_tmpl"] is not None and len(v["_tmpl"])}
        pms.append({"file": f.stem, "id": r["id"], "pos": pos, "gap_s": gap, "corrs": corrs, "truncated": r["truncated"]})
    scores = carto_pm_scores()
    S_xyz = S if len(S) else np.zeros((0, 3))

    def local_bipolar(x):
        d = np.linalg.norm(car["xyz"] - x, axis=1)
        near = bip[(d <= 6.0) & (bip < 50)]
        return round(float(np.median(near)), 2) if len(near) else None
    for k, v in templates.items():
        if not v["vt_like"]:
            continue
        m = sorted([(p["corrs"].get(k), p) for p in pms if p["corrs"].get(k) is not None], key=lambda x: -x[0])
        good = [(c, p) for c, p in m if c >= PM_MATCH and p["pos"] is not None and p["gap_s"] <= MAX_GAP_S]
        v["pace_maps_matching_carto_score"] = sum(1 for p in pms if scores.get((p["id"], v["id"]), -1) >= PM_MATCH)
        v["pace_maps_matching_pearson"] = len([1 for c, p in m if c >= PM_MATCH])
        v["pace_maps_matching_with_position"] = len(good)
        v["best_pace_map_corr"] = round(m[0][0], 2) if m else None
        if good:
            c, p = good[0]
            ex = p["pos"]
            v["exit_estimate"] = {
                "from": f"{p['file']} (corr {c:.2f})", "position_gap_s": round(p["gap_s"], 1),
                "region": label(ex) if frame else None,
                "bipolar_mV_within_6mm": local_bipolar(ex),
                "distance_to_nearest_ablation_mm": round(float(np.linalg.norm(S_xyz - ex, axis=1).min()), 1) if len(S_xyz) else None,
                "xyz_carto": [round(float(x), 1) for x in ex]}
    for v in templates.values():
        v.pop("_tmpl", None)
    summary["paso_templates"] = templates
    summary["pace_maps"] = {"count": len(pms), "with_truncated_ecg": sum(p["truncated"] for p in pms),
                            "carto_scores_found": bool(scores),
                            "with_position_within_3s": int(sum(1 for p in pms if p["gap_s"] is not None and p["gap_s"] <= MAX_GAP_S)),
                            "median_position_gap_s": round(float(np.median([p["gap_s"] for p in pms if p["gap_s"] is not None])), 1) if pms else None}
    summary["rf_window_found"] = bool(rf)
else:
    summary["paso_templates"] = "no PaSoExport"

(out / "carto_summary.json").write_text(json.dumps(summary, indent=1, default=str))
print(json.dumps(summary, indent=1, default=str))

try:
    import matplotlib; matplotlib.use("Agg"); import matplotlib.pyplot as plt
    fig = plt.figure(figsize=(14, 6))
    for k, (el, az) in enumerate([(20, -60), (20, 120)]):
        a3 = fig.add_subplot(1, 2, k + 1, projection="3d")
        if main in meshes and len(meshes[main][1]):
            V, T = meshes[main]
            a3.plot_trisurf(V[:, 0], V[:, 1], V[:, 2], triangles=T, color="0.85", alpha=0.15, linewidth=0)
        sc = a3.scatter(*car["xyz"].T, c=np.clip(bip, 0, 1.5), cmap="RdYlGn", s=6, vmin=0, vmax=1.5)
        if len(S):
            a3.scatter(*S.T, c="k", s=25, label="ablation sites (VisiTag)")
        a3.view_init(el, az); a3.set_axis_off()
    fig.colorbar(sc, ax=fig.axes, shrink=0.6, label="bipolar voltage (mV, clipped at 1.5)")
    if len(S):
        fig.axes[0].legend(loc="upper left")
    fig.suptitle(f"CARTO map '{main}': bipolar voltage and ablation sites")
    fig.savefig(out / "voltage_ablation.png", dpi=90)
except Exception as e:
    print("figure failed:", e)
