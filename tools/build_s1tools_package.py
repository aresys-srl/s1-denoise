#!/usr/bin/env python
# SPDX-FileCopyrightText: Aresys S.r.l. <info@aresys.it>
# SPDX-License-Identifier: MIT

"""Generate the package to upload to https://github.com/s1tools/s1-denoise.

Build the sdist from the last commit of the current branch, unpack it without PKG-INFO, check that it
contains no links to the documentation or to missing files, and write in dist/s1tools/:

- s1_denoise-<version>/: the files to upload
- s1_denoise-<version>.zip: the same files, to download them from a remote machine

The version is the one in src/s1_denoise/__init__.py. Run it from the s1tools-sdist branch, after merging main:

    python tools/build_s1tools_package.py
"""

import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUTPUT_DIR = ROOT / "dist" / "s1tools"
MAIN_BRANCH = "main"

NOTICE = "This repository is a read-only copy of the source code."
FORBIDDEN = ("opensource.aresys.it", "/actions/workflows/", "aresys-srl/s1-denoise/releases")


def git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True)


def check_package(package: Path) -> list[str]:
    """Return the problems which make the package not suitable for the upload."""
    readme = (package / "README.md").read_text(encoding="utf-8")
    problems = []
    if NOTICE not in readme:
        problems.append("README.md: missing notice about the official repository (is this the s1tools-sdist branch?)")
    for name in ("README.md", "pyproject.toml"):
        for number, line in enumerate((package / name).read_text(encoding="utf-8").splitlines(), start=1):
            problems += [f"{name}:{number}: link to remove ({text})" for text in FORBIDDEN if text in line]
    for target in re.findall(r"\]\(([^)\s]+)\)", readme):
        if not re.match(r"https?://|mailto:|#", target) and not (package / target.split("#")[0]).exists():
            problems.append(f"README.md: link to a file not in the package ({target})")
    return problems


def main() -> None:
    if git("status", "--porcelain", "--untracked-files=no").stdout.strip():
        sys.exit("Error: uncommitted changes, commit them first: the package is built from the last commit")
    if git("merge-base", "--is-ancestor", MAIN_BRANCH, "HEAD").returncode != 0:
        print(f"Warning: {MAIN_BRANCH} has commits not merged in this branch, the package may be outdated")

    with tempfile.TemporaryDirectory() as tmp_name:
        tmp = Path(tmp_name)
        source, unpacked = tmp / "source", tmp / "unpacked"

        subprocess.run(["git", "archive", "--output", str(tmp / "source.tar"), "HEAD"], cwd=ROOT, check=True)
        shutil.unpack_archive(tmp / "source.tar", source)

        build = [sys.executable, "-m", "build", "--sdist", "--outdir", str(tmp), str(source)]
        result = subprocess.run(build, cwd=tmp, capture_output=True, text=True)
        if result.returncode != 0:
            sys.exit(f"Error: sdist build failed\n{result.stdout}{result.stderr}")

        shutil.unpack_archive(next(tmp.glob("*.tar.gz")), unpacked)
        package = next(unpacked.iterdir())
        (package / "PKG-INFO").unlink()

        if problems := check_package(package):
            sys.exit("Error: package not generated\n" + "\n".join(f"  - {problem}" for problem in problems))

        destination = OUTPUT_DIR / package.name
        shutil.rmtree(destination, ignore_errors=True)
        shutil.copytree(package, destination)
        archive_path = shutil.make_archive(str(destination), "zip", root_dir=destination)

    commit = git("rev-parse", "--short", "HEAD").stdout.strip()
    print(f"Package {destination.name} generated from commit {commit}:")
    print(f"  folder: {destination}")
    print(f"  zip:    {archive_path}")


if __name__ == "__main__":
    main()
