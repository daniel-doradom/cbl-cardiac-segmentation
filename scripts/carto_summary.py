"""Summarise one CARTO 3 text export: maps, main map voltage/LAT, rhythm during mapping,
VisiTag ablation sites, PaSo templates and pace maps. Writes carto_summary.json + a figure.
Usage: python -I scripts/carto_summary.py EXPORT_ROOT OUT_DIR [--map NAME]
(EXPORT_ROOT = folder holding *_car.txt, searched recursively if deeper. The main map is the
one with the most points unless --map names it, e.g. --map "1-LV NSR".)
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
car = read_car(src / f"{main}_car.txt")
bip, uni, lat = car["bip"], car["uni"], car["lat"]
summary["main_map"] = {
    "name": main, "points": int(len(bip)),
    "bipolar_mV": {"median": round(float(np.median(bip)), 2), "dense_scar_lt_0.5": int((bip < 0.5).sum()),
                   "border_0.5_1.5": int(((bip >= 0.5) & (bip < 1.5)).sum()), "normal_ge_1.5": int((bip >= 1.5).sum())},
    "unipolar_mV_median": round(float(np.median(uni)), 2),
    "points_with_LAT": int((lat > -9999).sum()),
}

# rhythm during mapping (lead II of every 10th point's 2.5-s ECG export)
cls = []
sos = butter(2, [5, 30], btype="band", fs=1000, output="sos")
for f in sorted(src.glob(f"{main}_P*_ECG_Export.txt"))[::10]:
    L = f.read_text(errors="replace").splitlines()
    hdr = [h.split("(")[0] for h in re.split(r"\s{2,}", L[3].strip())]
    if "II" not in hdr:
        continue
    try:
        x = np.array([[float(v) for v in l.split()] for l in L[4:] if l.strip()])[:, hdr.index("II")]
    except Exception:
        continue
    y = np.abs(sosfiltfilt(sos, x))
    pk, _ = find_peaks(y, height=0.4 * y.max(), distance=250)
    if len(pk) >= 3:
        cls.append(float(np.median(np.diff(pk))))
cls = np.array(cls)
summary["rhythm_during_main_map"] = (
    {"points_sampled": int(len(cls)), "cl_ms_median": float(np.median(cls)),
     "cl_ms_p10_p90": np.percentile(cls, [10, 90]).round(0).tolist(),
     "fraction_cl_lt_700": round(float((cls < 700).mean()), 2)} if len(cls) else None)

# anatomical frame (only if landmarks exist): aortic valve, apex, RV, PA
def find_mesh(*keys):
    for k, v in meshes.items():
        if any(s in k.upper() for s in keys) and len(v[0]):
            return v[0]
    return None

frame = None
LV = meshes[main][0] if main in meshes else car["xyz"]
ao, rvm, pa = find_mesh("NCC", "RCC", "LCC", "AO"), find_mesh("RV"), find_mesh("PA")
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

summary["region_labels"] = "rough frame from aortic valve, apex, RV and PA meshes" if frame else "not available (landmark meshes missing)"

# VisiTag ablation sites
sites_f = src / "VisiTagExport" / "Sites.txt"
S = np.zeros((0, 3))
if sites_f.exists():
    lines = [l.split() for l in sites_f.read_text(errors="replace").splitlines() if l.strip()]
    hdr = lines[0]; col = {h: i for i, h in enumerate(hdr)}
    rows = np.array([[float(x) for x in r] for r in lines[1:]]) if len(lines) > 1 else np.zeros((0, len(hdr)))
    if len(rows):
        S = rows[:, [col["X"], col["Y"], col["Z"]]]
        dur = rows[:, col["DurationTime"]]
        d = np.linalg.norm(car["xyz"][None] - S[:, None], axis=2)
        sb = bip[d.argmin(1)]
        info = {"count": int(len(S)), "total_rf_s": round(float(dur.sum())),
                "at_dense_scar_lt_0.5": int((sb < 0.5).sum()), "at_border_0.5_1.5": int(((sb >= 0.5) & (sb < 1.5)).sum()),
                "at_normal_ge_1.5": int((sb >= 1.5).sum()),
                "median_distance_to_nearest_map_point_mm": round(float(np.median(d.min(1))), 1)}
        if "AverageForce" in col:
            info["median_force_g"] = round(float(np.median(rows[:, col["AverageForce"]])), 1)
        if frame:
            info["rough_region_counts"] = Counter(label(p) for p in S).most_common()
            if len(S) > 1:
                from scipy.cluster.hierarchy import fcluster, linkage
                cl = fcluster(linkage(S, "single"), 10, "distance")
            else:
                cl = np.array([1])
            cls_ = []
            for c in np.unique(cl):
                i = np.where(cl == c)[0]
                cls_.append({"sites": int(len(i)), "rf_s": round(float(dur[i].sum())), "region": label(S[i].mean(0)),
                             "median_bipolar_mV": round(float(np.median(sb[i])), 2)})
            info["clusters_10mm"] = sorted(cls_, key=lambda c: -c["sites"])[:8]
        summary["ablation_sites"] = info
    else:
        summary["ablation_sites"] = {"count": 0}
else:
    summary["ablation_sites"] = "no VisiTagExport"

# PaSo templates and pace maps
paso = src / "PaSoExport"
if paso.exists():
    tpl, pms = {}, []
    for f in sorted(paso.glob("IS*.txt")):
        L = f.read_text(errors="replace").splitlines()
        if L and L[0].startswith("ID"):
            m = re.search(r"Cycle Length:\s*(\d+)", "\n".join(L[:8]))
            tpl[f.stem] = {"name": L[1].split(":", 1)[1].strip(), "cl_ms": int(m.group(1)) if m else None}
    for f in paso.glob("PM*.txt"):
        L = f.read_text(errors="replace").splitlines()
        m = re.search(r"Best Matched IS:\s*(-?\d+)", "\n".join(L[:6]))
        pms.append(int(m.group(1)) if m else None)
    summary["paso_templates"] = tpl
    summary["pace_maps"] = {"count": len(pms), "best_matched_template": Counter(pms).most_common()}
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
