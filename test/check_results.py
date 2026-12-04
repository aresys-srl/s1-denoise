#!/usr/bin/env python
# SPDX-FileCopyrightText: Aresys S.r.l. <info@aresys.it>
# SPDX-License-Identifier: MIT

"""
Check the results of the integration tests.

The integration tests run the processor on each test job order, keeping the log of each run in
``<logs>/<job order>.log`` and its outputs in ``<results>/<variant>/<product>/<noise XML>``, where
the variant is ``with-L0N`` for the job orders ending in ``-l0n`` and ``without-L0N`` otherwise.

This script:

- reads from the logs the mean and maximum absolute error on denoising of each output against the
  nominal noise of the product, and fails if any mean absolute error is 1 dB or more or if no error
  has been computed at all;
- compares the outputs with the reference outputs of the latest version saved under the reference
  root (``<reference root>/<version>/<variant>/<product>/<noise XML>``): the XML trees must have the
  same structure, integer and text values must be identical and floating point values must agree
  within a relative tolerance. It fails if any output differs from its reference or if any
  reference output has not been produced; outputs without a reference are only reported;
- writes a Markdown summary, e.g. to ``$GITHUB_STEP_SUMMARY``.

Only the Python standard library is used.
"""

import argparse
import math
import re
import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

VARIANTS = ("with-L0N", "without-L0N")
MAE_THRESHOLD_DB = 1.0

OUTPUT_RE = re.compile(r"Written output to .*/([^/]+)/([^/]+\.xml)\s*$")
MAE_RE = re.compile(r"[Mm]ean absolute error on denoising: ([0-9eE+.\-]+) dB")
MAX_RE = re.compile(r"Maximum absolute error on denoising: ([0-9eE+.\-]+) dB")
VERSION_RE = re.compile(r"^\d+(\.\d+)*$")


@dataclass
class FileResult:
    """Checks of one output XML file."""

    variant: str
    product: str
    name: str
    job_order: str = ""
    mae: float | None = None
    max_err: float | None = None
    ref_status: str = "no reference"  # "ok", "differs", "missing", "no reference"
    ref_max_rel_diff: float | None = None
    ref_message: str = ""


@dataclass
class JobOrderSummary:
    """Aggregated checks of the outputs of one job order."""

    files: list = field(default_factory=list)


def variant_of(job_order: str) -> str:
    return "with-L0N" if job_order.endswith("-l0n") else "without-L0N"


def parse_logs(logs_dir: Path) -> dict:
    """Return {(variant, product, file name): FileResult} from the logs of the runs."""
    results = {}
    for log in sorted(logs_dir.glob("*.log")):
        job_order = log.stem
        variant = variant_of(job_order)
        current = None
        with open(log, encoding="utf-8", errors="replace") as f:
            for line in f:
                if m := OUTPUT_RE.search(line):
                    product, name = m.groups()
                    current = FileResult(variant, product, name, job_order)
                    results[(variant, product, name)] = current
                elif current is not None and (m := MAE_RE.search(line)):
                    current.mae = float(m.group(1))
                elif current is not None and (m := MAX_RE.search(line)):
                    current.max_err = float(m.group(1))
    return results


def latest_reference(reference_root: Path, exclude_version: str | None) -> Path | None:
    """Return the reference folder of the latest version, skipping `exclude_version`."""
    if not reference_root.is_dir():
        return None
    versions = [
        d for d in reference_root.iterdir() if d.is_dir() and VERSION_RE.match(d.name) and d.name != exclude_version
    ]
    if not versions:
        return None
    return max(versions, key=lambda d: tuple(int(x) for x in d.name.split(".")))


def _parse_tokens(text: str):
    """Split a text value in tokens, returning (kind, values) with kind in 'int', 'float', 'text'."""
    tokens = text.split()
    try:
        return "int", [int(t) for t in tokens]
    except ValueError:
        pass
    try:
        return "float", [float(t) for t in tokens]
    except ValueError:
        return "text", text.strip()


def compare_xml(new_path: Path, ref_path: Path, rtol: float) -> tuple[bool, float, str]:
    """
    Compare two noise XML files.

    Returns
    -------
    equal : bool
        True if the files agree within the tolerance.
    max_rel_diff : float
        Maximum relative difference over all floating point values.
    message : str
        First difference found, empty if the files agree.
    """
    max_rel = 0.0
    first_diff = ""

    def walk(new, ref, path):
        nonlocal max_rel, first_diff
        here = f"{path}/{ref.tag}"
        if new.tag != ref.tag:
            first_diff = first_diff or f"{here}: tag {new.tag!r} instead of {ref.tag!r}"
            return
        if new.attrib != ref.attrib:
            first_diff = first_diff or f"{here}: attributes {new.attrib} instead of {ref.attrib}"
        if len(new) != len(ref):
            first_diff = first_diff or f"{here}: {len(new)} children instead of {len(ref)}"
            return
        if len(ref) == 0:
            kind_new, val_new = _parse_tokens(new.text or "")
            kind_ref, val_ref = _parse_tokens(ref.text or "")
            if kind_ref == "float" and kind_new in ("int", "float"):
                if len(val_new) != len(val_ref):
                    first_diff = first_diff or f"{here}: {len(val_new)} values instead of {len(val_ref)}"
                    return
                for i, (a, b) in enumerate(zip(val_new, val_ref, strict=True)):
                    rel = abs(a - b) / abs(b) if b != 0 else (0.0 if a == 0 else math.inf)
                    max_rel = max(max_rel, rel)
                    if rel > rtol and not first_diff:
                        first_diff = f"{here}[{i}]: {a:.6e} instead of {b:.6e} (relative difference {rel:.1e})"
            elif (kind_new, val_new) != (kind_ref, val_ref):
                first_diff = (
                    first_diff
                    or f"{here}: {(new.text or '').strip()[:60]!r} instead of {(ref.text or '').strip()[:60]!r}"
                )
        for child_new, child_ref in zip(new, ref, strict=True):
            walk(child_new, child_ref, here)

    try:
        walk(ET.parse(new_path).getroot(), ET.parse(ref_path).getroot(), "")
    except ET.ParseError as e:
        return False, math.inf, f"XML parse error: {e}"
    return not first_diff, max_rel, first_diff


def compare_with_reference(results: dict, results_dir: Path, reference: Path | None, rtol: float) -> list:
    """Fill the reference checks of `results`; return the notes on the variants without reference."""
    notes = []
    for variant in VARIANTS:
        new_dir = results_dir / variant
        produced = {(variant, p.parent.name, p.name): p for p in new_dir.glob("*/*.xml")}
        for key in produced:
            results.setdefault(key, FileResult(*key))

        ref_dir = reference / variant if reference else None
        if ref_dir is None or not ref_dir.is_dir():
            notes.append(f"No reference outputs for {variant}: comparison skipped")
            continue

        for ref_path in sorted(ref_dir.glob("*/*.xml")):
            key = (variant, ref_path.parent.name, ref_path.name)
            res = results.setdefault(key, FileResult(*key))
            if key not in produced:
                res.ref_status = "missing"
                res.ref_message = "reference output not produced"
                continue
            equal, max_rel, message = compare_xml(produced[key], ref_path, rtol)
            res.ref_status = "ok" if equal else "differs"
            res.ref_max_rel_diff = max_rel
            res.ref_message = message
    return notes


def fmt(value: float | None, spec: str = ".2e") -> str:
    return "–" if value is None else format(value, spec)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[1])
    parser.add_argument("--logs", type=Path, required=True, help="folder with the <job order>.log files")
    parser.add_argument("--results", type=Path, required=True, help="folder with the with-L0N and without-L0N outputs")
    parser.add_argument(
        "--reference-root", type=Path, help="folder with the reference outputs, one subfolder per version"
    )
    parser.add_argument("--exclude-version", help="version not to use as reference (e.g. the version being released)")
    parser.add_argument("--rtol", type=float, default=1e-5, help="relative tolerance on floating point values")
    parser.add_argument(
        "--reference-report-only", action="store_true", help="report the differences from the reference without failing"
    )
    parser.add_argument("--summary", type=Path, help="Markdown file to append the summary to")
    parser.add_argument("--title", default="Integration tests", help="title of the summary")
    args = parser.parse_args()

    results = parse_logs(args.logs)
    reference = latest_reference(args.reference_root, args.exclude_version) if args.reference_root else None
    notes = compare_with_reference(results, args.results, reference, args.rtol)

    files = sorted(results.values(), key=lambda r: (r.variant, r.job_order, r.product, r.name))
    high_mae = [r for r in files if r.mae is not None and abs(r.mae) >= MAE_THRESHOLD_DB]
    ref_failures = [r for r in files if r.ref_status in ("differs", "missing")]
    no_mae = not any(r.mae is not None for r in files)

    # Summary per job order
    by_jo = {}
    for r in files:
        label = r.job_order or ("(not produced)" if r.ref_status == "missing" else "(not in the logs)")
        by_jo.setdefault((r.variant, label), JobOrderSummary()).files.append(r)

    lines = [f"## {args.title}", ""]
    if reference:
        lines.append(f"Reference: `{reference}` (relative tolerance {args.rtol:g})")
    else:
        lines.append("Reference: none found, comparison skipped")
    lines.append("")
    lines += [f"> [!NOTE]\n> {n}" for n in notes]
    lines += [
        "",
        "| Variant | Job order | Files | Max MAE [dB] | Max error [dB] | Max rel. diff vs reference | Reference |",
        "|---|---|---:|---:|---:|---:|---|",
    ]
    for (variant, jo), s in by_jo.items():
        maes = [abs(r.mae) for r in s.files if r.mae is not None]
        maxs = [r.max_err for r in s.files if r.max_err is not None]
        rels = [r.ref_max_rel_diff for r in s.files if r.ref_max_rel_diff is not None]
        statuses = {r.ref_status for r in s.files}
        if statuses & {"differs", "missing"}:
            ref = "❌ " + ", ".join(sorted(statuses & {"differs", "missing"}))
        elif statuses == {"ok"}:
            ref = "✅"
        elif "ok" in statuses:
            ref = "✅ (some without reference)"
        else:
            ref = "–"
        mae_mark = " ❌" if maes and max(maes) >= MAE_THRESHOLD_DB else ""
        lines.append(
            f"| {variant} | {jo} | {len(s.files)} | {fmt(max(maes) if maes else None)}{mae_mark} "
            f"| {fmt(max(maxs) if maxs else None)} | {fmt(max(rels) if rels else None, '.1e')} | {ref} |"
        )

    problems = []
    if no_mae:
        problems.append("No mean absolute error on denoising found in the logs")
    problems += [f"{r.variant}/{r.product}/{r.name}: mean absolute error {r.mae:.2e} dB" for r in high_mae]
    problems += [f"{r.variant}/{r.product}/{r.name}: {r.ref_message}" for r in ref_failures]
    if problems:
        lines += ["", "<details><summary>Problems</summary>", "", *[f"- {p}" for p in problems], "", "</details>"]
    lines.append("")
    text = "\n".join(lines)

    print(text)
    if args.summary:
        with open(args.summary, "a", encoding="utf-8") as f:
            f.write(text + "\n")

    failed = False
    if no_mae:
        print("::error::No mean absolute error on denoising found in the logs")
        failed = True
    for r in high_mae:
        print(f"::error::Mean absolute error on denoising of {r.mae:.2e} dB for {r.variant}/{r.product}/{r.name}")
        failed = True
    level = "warning" if args.reference_report_only else "error"
    for r in ref_failures:
        print(f"::{level}::Output differs from reference: {r.variant}/{r.product}/{r.name}: {r.ref_message}")
        failed = failed or not args.reference_report_only
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
