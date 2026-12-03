"""Tests for the Halifax BSPM reader and VT measurement, on synthetic recordings."""

import json

import numpy as np
import pytest

from vtseg.cli import main
from vtseg.ecg.bspm import ELECTRODES, BspmFormatError, read_channels, read_header, twelve_lead
from vtseg.ecg.measure import measure

FS = 8192
NCH = 154
NSPC = 512
RECORD = 32 + NSPC * NCH * 4
RESOL = 1.25e-7  # volts per count


def write_bspm(path, signals_mv: dict[int, np.ndarray], seconds: float, flags=None):
    """Write a minimal H1/H2 file; signals_mv maps channel -> samples in mV."""
    n = int(seconds * FS) // NSPC * NSPC
    data = np.zeros((n, NCH), dtype=np.int64)
    for ch, sig in signals_mv.items():
        data[:, ch] = np.round(sig[:n] / (RESOL * 1e3)).astype(np.int64) << 8
    h1 = bytearray(b" " * RECORD)
    h1[0:2] = b"H1"
    h1[402:406] = f"{NCH:<4d}".encode()
    h1[406:410] = f"{NSPC:<4d}".encode()
    h1[410:412] = b"24"
    h1[412:418] = f"{122:<6d}".encode()
    h1[566:568] = b"32"
    h1[568:574] = f"{0:<6d}".encode()
    h2 = bytearray(b" " * RECORD)
    h2[0:2] = b"H2"
    for j in range(NCH):
        off = 32 + 32 * j
        h2[off + 12:off + 20] = b"0.125E-6"  # as in real recordings
        h2[off + 31:off + 32] = (flags or {}).get(j, "O").encode()
    with open(path, "wb") as fh:
        fh.write(bytes(h1))
        fh.write(bytes(h2))
        for r in range(n // NSPC):
            fh.write(b"\0" * 32)
            fh.write(data[r * NSPC:(r + 1) * NSPC].astype("<i4").tobytes())
    return n


def vt_signals(seconds: float, cl_ms: float, v1_sign: float):
    """A train of wide biphasic complexes: positive in II/aVF-forming LL, sign in V1."""
    t = np.arange(int(seconds * FS)) / FS
    beat = np.zeros_like(t)
    for c in np.arange(0.5, seconds, cl_ms / 1000):
        beat += np.exp(-((t - c) / 0.03) ** 2)
    ch = lambda e: e + 1
    sig = {ch(ELECTRODES["RA"]): -0.3 * beat, ch(ELECTRODES["LA"]): 0.2 * beat,
           ch(ELECTRODES["LL"]): 0.8 * beat}
    for v, gain in zip(("V1", "V2", "V3", "V4", "V5", "V6"), (v1_sign, 0.6, 0.8, 1.0, 1.0, 0.9)):
        sig[ch(ELECTRODES[v])] = gain * beat + (0.3 * beat if v != "V1" else 0)
    return sig


def test_reader_roundtrip(tmp_path):
    path = tmp_path / "x.dat"
    sig = {10: np.linspace(-1, 1, FS)}
    n = write_bspm(path, sig, 1.0, flags={150: "U"})
    header = read_header(path)
    assert (header.channels, header.samples_per_record, header.sampling_hz) == (NCH, NSPC, 8192.0)
    assert header.data_records == n // NSPC
    assert header.flags[150] == "U"
    _, x = read_channels(path, [10])
    assert np.allclose(x[:, 0], sig[10][:n], atol=2e-4)
    _, window = read_channels(path, [10], start_s=0.5, duration_s=0.1)
    assert 0 < len(window) < n


def test_twelve_lead_uses_wilson_terminal(tmp_path):
    path = tmp_path / "x.dat"
    sig = vt_signals(2.0, 400, 1.0)
    write_bspm(path, sig, 2.0)
    _, leads = twelve_lead(path)
    ra, la, ll = (sig[ELECTRODES[k] + 1] for k in ("RA", "LA", "LL"))
    n = len(leads["I"])
    assert np.allclose(leads["I"], (la - ra)[:n], atol=1e-3)
    wct = (ra + la + ll) / 3
    assert np.allclose(leads["V1"], (sig[ELECTRODES["V1"] + 1] - wct)[:n], atol=1e-3)


@pytest.mark.parametrize("cl_ms, v1_sign, expected", [(300, 1.5, "RBBB-like"), (450, -1.5, "LBBB-like")])
def test_measure_finds_cycle_length_and_morphology(tmp_path, cl_ms, v1_sign, expected):
    path = tmp_path / "vt.dat"
    write_bspm(path, vt_signals(12.0, cl_ms, v1_sign), 12.0)
    r = measure(path)
    assert r["vt_run_found"]
    assert abs(r["cycle_length_ms"] - cl_ms) <= 5
    assert r["morphology"] == expected
    assert 45 <= r["frontal_axis_deg_unreliable"] <= 135  # inferior axis: LL dominates
    assert "frontal_axis_deg" not in r  # not reported (unreliable on BSPM)
    assert r["run_duration_s"] > 7


def test_measure_reports_no_run_for_slow_rhythm(tmp_path):
    path = tmp_path / "sinus.dat"
    write_bspm(path, vt_signals(12.0, 1000, 1.0), 12.0)
    assert measure(path)["vt_run_found"] is False


def test_flat_lead_is_flagged_bad(tmp_path):
    path = tmp_path / "vt.dat"
    sig = vt_signals(10.0, 350, 1.0)
    sig[ELECTRODES["V5"] + 1] = (sig[ELECTRODES["RA"] + 1] + sig[ELECTRODES["LA"] + 1]
                                 + sig[ELECTRODES["LL"] + 1]) / 3  # equals WCT -> flat lead
    write_bspm(path, sig, 10.0)
    assert "V5" in measure(path)["bad_leads"]


def test_not_a_bspm_file(tmp_path):
    path = tmp_path / "bad.dat"
    path.write_bytes(b"XX" + b"\0" * 1000)
    with pytest.raises(BspmFormatError):
        read_header(path)


def test_cli_writes_json_and_summary(tmp_path):
    path = tmp_path / "vt.dat"
    write_bspm(path, vt_signals(10.0, 350, 1.5), 10.0)
    out = tmp_path / "out"
    assert main(["ecg-measure", str(path), "--output", str(out)]) == 0
    result = json.loads((out / "vt.json").read_text())
    assert abs(result["cycle_length_ms"] - 350) <= 5
    assert "_plot" not in result
    assert (out / "summary.tsv").read_text().startswith("file\t")


def test_paced_train_is_not_counted_as_vt(tmp_path):
    path = tmp_path / "paced.dat"
    sig = vt_signals(10.0, 400, -1.5)
    t = np.arange(int(10.0 * FS)) / FS
    spikes = np.zeros_like(t)
    for c in np.arange(0.5, 10.0, 0.4):
        spikes[int((c - 0.03) * FS)] = 5.0  # 5 mV one-sample stimulus 30 ms before each QRS
    for e in ELECTRODES.values():
        sig[e + 1] = sig[e + 1] + spikes * (1 if e % 2 else -1)
    write_bspm(path, sig, 10.0)
    r = measure(path)
    assert r["pacing_spikes"] >= 20
    assert r["vt_run_found"] is False


def test_spikes_ignore_sharp_qrs_at_500hz():
    from vtseg.ecg.measure import spikes_in_array
    fs = 500
    t = np.arange(10 * fs) / fs
    qrs = sum(1.5 * np.exp(-((t - c) / 0.012) ** 2) for c in np.arange(0.5, 10, 0.8))
    x = np.column_stack([qrs * g for g in (1.0, 0.8, -0.6, 1.2)])
    assert len(spikes_in_array(x, fs)) == 0
    x[1000, :] += 3.0  # a one-sample pacing stimulus
    assert list(spikes_in_array(x, fs)) == [1000]
