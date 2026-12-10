#!/usr/bin/env python3
"""Generate dsp-core's singing_materials/data.rs from phonon-peak JSON exports.

Usage:
    python3 gen_data_rs.py                  # every *.json next to this script
    python3 gen_data_rs.py a.json b.json    # just these files, in this order
    python3 gen_data_rs.py -o other/path.rs # write somewhere else
    python3 gen_data_rs.py --temps 100 300  # choose the thermal temperatures (K)

Each JSON file becomes one `Material`. Only the athermal peaks are read: the
per-species peaks under `by_temp.athermal.peaks`, followed by the
whole-material peaks from `by_temp.athermal.total.peaks.total` as a species
named "total". Chart data and the JSON's own thermal fits are ignored.

Temperature changes peak heights only, never positions or widths. For each
temperature in --temps, every athermal peak's density is multiplied by the
Bose-Einstein occupation of a phonon at that peak's frequency,
    n(f, T) = 1 / (exp(h f / k_B T) - 1),
as in SingingMaterials' dos_stats.scale_by_occupation. The peak frequencies
in the JSON are audible pitches, so they are mapped back to phonon
frequencies with the file's `pitch_map` first.

Data from: https://github.com/lucydot/SingingMaterialsSite/tree/main/site/data/materials
"""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_OUTPUT = (
    SCRIPT_DIR.parent / "dsp-core" / "src" / "engines" / "singing_materials" / "data.rs"
)
RUST_EDITION = "2024"
U16_MAX = 0xFFFF
DEFAULT_TEMPS = (300, 600)  # K; athermal (0) is always emitted first
ATHERMAL = "athermal"

# Exact SI values (as in scipy.constants).
PLANCK = 6.62607015e-34  # J s
BOLTZMANN = 1.380649e-23  # J / K


class DataError(Exception):
    pass


# ---------------------------------------------------------------- literals


def as_float(x: object, where: str) -> float:
    """Validate a JSON number and return it as a finite float."""
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        raise DataError(f"{where}: expected a number, got {x!r}")
    x = float(x)
    if not math.isfinite(x):
        raise DataError(f"{where}: non-finite value {x!r}")
    return x


def rust_f32(x: object, where: str) -> str:
    """Format a number as a Rust float literal (always has '.' or an exponent)."""
    s = repr(as_float(x, where))  # shortest round-tripping form, e.g. "1.0", "0.7386", "1e-05"
    if "." not in s and "e" not in s:
        s += ".0"
    return s


_RUST_ESCAPES = {'"': '\\"', "\\": "\\\\", "\n": "\\n", "\r": "\\r", "\t": "\\t", "\0": "\\0"}


def rust_str(s: object, where: str) -> str:
    """Format a string as a Rust string literal."""
    if not isinstance(s, str):
        raise DataError(f"{where}: expected a string, got {s!r}")
    out = []
    for ch in s:
        if ch in _RUST_ESCAPES:
            out.append(_RUST_ESCAPES[ch])
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            out.append(f"\\u{{{ord(ch):x}}}")
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


def format_temp(temp: int) -> str:
    """0 -> 'athermal', 300 -> '300K'."""
    return ATHERMAL if temp == 0 else f"{temp}K"


# ---------------------------------------------------------------- physics


def bose_einstein(phonon_hz: float, temp: int) -> float:
    """Bose-Einstein occupation of a phonon mode at `phonon_hz` and `temp` K.

    Non-positive frequencies get 0.0, as in SingingMaterials (the occupation
    diverges at zero energy).
    """
    if phonon_hz <= 0.0:
        return 0.0
    return 1.0 / math.expm1(PLANCK * phonon_hz / (BOLTZMANN * temp))


def audible_to_phonon_hz(settings: object, where: str) -> float:
    """Factor converting an audible peak frequency (Hz) back to its phonon frequency (Hz).

    `pitch_map` says `THz` terahertz of phonon frequency maps to `Hz` hertz of audible pitch.
    """
    try:
        pitch_map = settings["pitch_map"]
        thz = as_float(pitch_map["THz"], f"{where}.pitch_map.THz")
        hz = as_float(pitch_map["Hz"], f"{where}.pitch_map.Hz")
    except (KeyError, TypeError):
        raise DataError(f"{where}: missing 'pitch_map' with 'THz' and 'Hz'") from None
    if thz <= 0.0 or hz <= 0.0:
        raise DataError(f"{where}: pitch_map values must be positive")
    return thz * 1e12 / hz


# ---------------------------------------------------------------- emitters


class Species:
    """One species' athermal peaks, ready to emit at any temperature."""

    def __init__(self, name: str, data: object, phonon_per_audible: float, where: str):
        self.name = name
        self.where = where
        if not isinstance(data, dict):
            raise DataError(f"{where}: expected an object")
        try:
            freqs, widths, densities = data["freq"], data["width"], data["D"]
        except KeyError as e:
            raise DataError(f"{where}: missing key {e}") from None
        if not (len(freqs) == len(widths) == len(densities)):
            raise DataError(
                f"{where}: freq/width/D lengths differ "
                f"({len(freqs)}/{len(widths)}/{len(densities)})"
            )

        freqs = [as_float(f, f"{where}.freq[{i}]") for i, f in enumerate(freqs)]
        widths = [as_float(w, f"{where}.width[{i}]") for i, w in enumerate(widths)]
        self.densities = [as_float(d, f"{where}.D[{i}]") for i, d in enumerate(densities)]
        if any(d < 0.0 for d in self.densities):
            raise DataError(f"{where}: negative density in D")
        self.phonon_hz = [f * phonon_per_audible for f in freqs]

        if freqs:
            # Frequencies become ratios relative to the athermal peak with the
            # largest density (first one wins on a tie), so that peak gets
            # exactly 1.0. The same reference is used at every temperature, so
            # the ratios (peak positions) never change with temperature.
            base_idx = max(range(len(self.densities)), key=self.densities.__getitem__)
            base_freq = freqs[base_idx]
            if base_freq <= 0.0:
                raise DataError(f"{where}: base frequency freq[{base_idx}] = {base_freq} is not positive")
            self.freq_ratios = [1.0 if i == base_idx else f / base_freq for i, f in enumerate(freqs)]
            # Widths are expressed relative to the same base frequency.
            self.width_ratios = [w / base_freq for w in widths]
        else:
            self.freq_ratios = []
            self.width_ratios = []

    def emit(self, temp: int) -> str:
        where = f"{self.where} at {format_temp(temp)}"
        if temp == 0:
            densities = self.densities
        else:
            densities = [d * bose_einstein(f, temp) for d, f in zip(self.densities, self.phonon_hz)]

        if densities:
            # Densities are rescaled to sum to 1.0, keeping their proportions.
            density_sum = math.fsum(densities)
            if density_sum <= 0.0:
                raise DataError(f"{where}: densities sum to {density_sum}, cannot normalize")
            densities = [d / density_sum for d in densities]

        peaks = [
            "Peak {"
            f" freq_ratio: {rust_f32(r, f'{where}.freq[{i}] (ratio)')},"
            f" width_ratio: {rust_f32(w, f'{where}.width[{i}] (ratio)')},"
            f" density: {rust_f32(d, f'{where}.D[{i}] (normalized)')} }}"
            for i, (r, w, d) in enumerate(zip(self.freq_ratios, self.width_ratios, densities))
        ]
        return (
            f"PeaksBySpecies {{ species: {rust_str(self.name, where)}, "
            f"peaks: &[{', '.join(peaks)}] }}"
        )


def emit_material(path: Path, temps: list[int]) -> str:
    where = path.name
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise DataError(f"{where}: invalid JSON: {e}") from None

    entry = (doc.get("by_temp") or {}).get(ATHERMAL)
    if not isinstance(entry, dict):
        raise DataError(f"{where}: missing 'by_temp.{ATHERMAL}'")
    where_a = f"{where}.by_temp.{ATHERMAL}"

    peaks = entry.get("peaks")
    if not isinstance(peaks, dict):
        raise DataError(f"{where_a}: missing 'peaks' object")
    total_peaks = (entry.get("total") or {}).get("peaks")
    if not isinstance(total_peaks, dict) or "total" not in total_peaks:
        raise DataError(f"{where_a}: missing 'total.peaks.total'")

    species_scale = audible_to_phonon_hz(doc.get("settings"), f"{where}.settings")
    # The whole-material fit has its own settings; fall back to the per-species ones.
    total_scale = (
        audible_to_phonon_hz(doc["total_settings"], f"{where}.total_settings")
        if doc.get("total_settings") is not None
        else species_scale
    )

    # Follow the file's `labels` order, then any extra species it didn't list.
    species_order = doc.get("labels") or []
    order = [s for s in species_order if s in peaks]
    order += [s for s in peaks if s not in order]

    species = [Species(s, peaks[s], species_scale, f"{where_a}.peaks.{s}") for s in order]
    # Whole-material ("total") projection, appended after the per-species entries.
    species.append(Species("total", total_peaks["total"], total_scale, f"{where_a}.total.peaks.total"))

    by_temp = []
    for t in temps:
        label = format_temp(t)
        by_temp.append(
            f"PeaksByTemp {{ temp: {t}, formatted_temp: {rust_str(label, where)}, "
            f"peaks_by_species: &[{', '.join(sp.emit(t) for sp in species)}] }}"
        )

    mp_id = rust_str(doc.get("mp_id"), f"{where}.mp_id")
    name = rust_str(doc.get("name"), f"{where}.name")

    return (
        f"Material {{ mp_id: {mp_id}, name: {name}, "
        f"peaks_by_temp: &[{', '.join(by_temp)}] }}"
    )


def emit_file(paths: list[Path], temps: list[int]) -> str:
    materials = ",\n".join(emit_material(p, temps) for p in paths)
    return (
        f"// This file is @generated by singing-materials-data/{Path(__file__).name}\n"
        "// In general, it should not be edited by hand. Rerun that script to regenerate after a change in material data.\n\n"
        "use crate::engines::singing_materials::types::{Material, Peak, PeaksBySpecies, PeaksByTemp};\n\n"
        f"pub const MATERIALS: &[Material] = &[\n{materials},\n];\n"
    )


# ---------------------------------------------------------------- main


def rustfmt(source: str) -> str:
    exe = shutil.which("rustfmt")
    if exe is None:
        print("warning: rustfmt not found; writing unformatted output", file=sys.stderr)
        return source
    result = subprocess.run(
        [exe, "--edition", RUST_EDITION, "--emit", "stdout"],
        input=source,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        raise DataError(f"rustfmt rejected the generated code:\n{result.stderr}")
    return result.stdout


def write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("inputs", nargs="*", type=Path, help="JSON files (default: *.json next to this script)")
    parser.add_argument("-o", "--output", type=Path, default=DEFAULT_OUTPUT, help=f"default: {DEFAULT_OUTPUT}")
    parser.add_argument(
        "--temps", nargs="+", type=int, default=list(DEFAULT_TEMPS), metavar="K",
        help=f"temperatures in K to emit after athermal (default: {' '.join(map(str, DEFAULT_TEMPS))})",
    )
    parser.add_argument("--no-fmt", action="store_true", help="skip running rustfmt")
    args = parser.parse_args()

    bad = [t for t in args.temps if not 0 < t <= U16_MAX]
    if bad:
        parser.error(f"temperatures must be in 1..{U16_MAX} K, got {bad}")
    if len(set(args.temps)) != len(args.temps):
        parser.error(f"duplicate temperatures in {args.temps}")
    temps = [0] + args.temps

    inputs = args.inputs or sorted(SCRIPT_DIR.glob("*.json"))
    if not inputs:
        print(f"error: no JSON files found in {SCRIPT_DIR}", file=sys.stderr)
        return 1

    try:
        source = emit_file(inputs, temps)
        if not args.no_fmt:
            source = rustfmt(source)
    except (DataError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1

    # Nothing is written unless generation (and formatting) succeeded.
    write_atomic(args.output, source)
    print(f"wrote {len(inputs)} material(s) to {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
