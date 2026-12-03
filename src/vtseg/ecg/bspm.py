"""Read Halifax body-surface-mapping (BSPM) ``.dat`` recordings.

The format is the one written by the Dalhousie/Halifax mapping system used for
the NSHA and Penn ECGi-VT recordings. This reader follows the lab's Java
``ECGViewer`` plugin ``DATFile.java`` (itself a translation of Dr Horacek's
``dumpBspmSamples``):

- Header record ``H1`` is ASCII. Columns 402-406 hold the channel count,
  406-410 the samples per channel per data record, 410-412 the bits per sample,
  412-418 a sampling code (122 means 8192 Hz), 566-568 the channel-descriptor
  size and 568-574 the size of an optional third header.
- Header record ``H2`` starts at the record size, found as the first "H2" after
  the start of the file. Each channel descriptor holds the resolution in volts
  per count (columns 12-20) and a flag (column 31; ``U`` = unused).
- Data records follow the two (or three) headers. Each is a 32-byte record
  header plus ``samples x channels`` little-endian int32 values, sample-major.
  The voltage is ``(value >> 8) * resolution``.

Channels 0 and 1 are not ECG. Electrode ``n`` of the lab's 123-electrode layout
is channel ``n + 1``.

Headers carry a recording timestamp and an identifier: treat these files as
identifiable patient data and never copy header text into outputs.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

from vtseg.errors import VTSegError

SAMPLING_CODES = {488: 2048, 244: 4096, 122: 8192, 61: 16384}

# Electrode numbers in the lab's 123-electrode layout (lead_guide.png).
ELECTRODES = {"RA": 1, "LA": 2, "LL": 3, "V1": 25, "V2": 39, "V3": 54, "V4": 61, "V5": 72, "V6": 76}
TWELVE_LEADS = ("I", "II", "III", "aVR", "aVL", "aVF", "V1", "V2", "V3", "V4", "V5", "V6")


class BspmFormatError(VTSegError):
    pass


@dataclass
class BspmHeader:
    channels: int
    samples_per_record: int
    bits: int
    sampling_hz: float
    record_bytes: int
    header_records: int
    data_records: int
    resolution_v: np.ndarray
    flags: list[str] = field(default_factory=list)

    @property
    def total_samples(self) -> int:
        return self.data_records * self.samples_per_record

    @property
    def duration_s(self) -> float:
        return self.total_samples / self.sampling_hz


def _ascii_int(raw: bytes, start: int, end: int, name: str) -> int:
    text = raw[start:end].decode("ascii", "replace").strip()
    try:
        return int(text)
    except ValueError as exc:
        raise BspmFormatError(f"header field {name} is not an integer") from exc


def read_header(path: str | Path) -> BspmHeader:
    path = Path(path)
    size = path.stat().st_size
    with path.open("rb") as handle:
        head = handle.read(min(size, 2_000_000))
    if head[:2] != b"H1":
        raise BspmFormatError(f"{path.name}: first record is not H1")
    channels = _ascii_int(head, 402, 406, "channels")
    samples = _ascii_int(head, 406, 410, "samples per record")
    bits = _ascii_int(head, 410, 412, "bits")
    code = _ascii_int(head, 412, 418, "sampling code")
    descriptor = _ascii_int(head, 566, 568, "descriptor size")
    third = _ascii_int(head, 568, 574, "third header size")
    sampling = float(SAMPLING_CODES.get(code, 1e7 / code))
    record_bytes = head.find(b"H2", 1)
    if record_bytes <= 0:
        raise BspmFormatError(f"{path.name}: no H2 record found")
    if record_bytes != 32 + samples * channels * 4:
        raise BspmFormatError(f"{path.name}: record size does not match channels x samples")
    start = record_bytes + 32
    block = head[start:start + descriptor * channels].decode("ascii", "replace")
    if len(block) < descriptor * channels:
        raise BspmFormatError(f"{path.name}: channel descriptors are truncated")
    resolution = np.array(
        [float(block[j * descriptor + 12:j * descriptor + 20]) for j in range(channels)]
    )
    flags = [block[j * descriptor + 31] for j in range(channels)]
    header_records = 3 if third > 0 else 2
    data_records = max(0, size // record_bytes - header_records)
    return BspmHeader(channels, samples, bits, sampling, record_bytes, header_records,
                      data_records, resolution, flags)


def read_channels(
    path: str | Path,
    channels: list[int] | None = None,
    start_s: float = 0.0,
    duration_s: float | None = None,
) -> tuple[BspmHeader, np.ndarray]:
    """Return the header and samples in millivolts, shape (samples, channels).

    Reading is memory-mapped, so a 3 GB recording can be read one window and a
    few channels at a time.
    """
    header = read_header(path)
    if channels is None:
        channels = list(range(header.channels))
    if header.data_records == 0:
        return header, np.zeros((0, len(channels)), dtype=np.float32)
    per = header.samples_per_record
    first = int(start_s * header.sampling_hz) // per
    last = header.data_records if duration_s is None else min(
        header.data_records, int(np.ceil((start_s + duration_s) * header.sampling_hz / per)))
    if first >= last:
        return header, np.zeros((0, len(channels)), dtype=np.float32)
    words = header.record_bytes // 4
    mm = np.memmap(path, dtype="<i4", mode="r",
                   offset=header.header_records * header.record_bytes,
                   shape=(header.data_records, words))
    data = np.asarray(mm[first:last, 8:]).reshape(-1, header.channels)[:, channels]
    scale = (header.resolution_v[channels] * 1e3).astype(np.float64)  # mV per count
    return header, ((data >> 8).astype(np.float64) * scale).astype(np.float32)


def electrode_channel(electrode: int) -> int:
    return electrode + 1


def twelve_lead(path: str | Path, start_s: float = 0.0, duration_s: float | None = None
                ) -> tuple[BspmHeader, dict[str, np.ndarray]]:
    """Derive the standard 12 leads from the limb and precordial electrodes."""
    names = list(ELECTRODES)
    header, x = read_channels(path, [electrode_channel(ELECTRODES[n]) for n in names],
                              start_s, duration_s)
    e = {n: x[:, i].astype(np.float64) for i, n in enumerate(names)}
    wct = (e["RA"] + e["LA"] + e["LL"]) / 3.0
    leads = {
        "I": e["LA"] - e["RA"],
        "II": e["LL"] - e["RA"],
        "III": e["LL"] - e["LA"],
        "aVR": e["RA"] - (e["LA"] + e["LL"]) / 2,
        "aVL": e["LA"] - (e["RA"] + e["LL"]) / 2,
        "aVF": e["LL"] - (e["RA"] + e["LA"]) / 2,
    }
    for v in ("V1", "V2", "V3", "V4", "V5", "V6"):
        leads[v] = e[v] - wct
    return header, leads
