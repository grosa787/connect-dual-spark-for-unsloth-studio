#!/usr/bin/env python3
"""Run the offline native DFly2 math regression against the pinned source."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
from types import ModuleType

HERE = Path(__file__).resolve().parent
PATCH = HERE.parents[1] / "dual_spark/patches/dfly2-b12827.patch"
PATCH_SHA256 = "cc5a4e799973109a3f64d863381e5ea7139f62ec0ceba6d8873260a9e0714296"
ARCHIVE_SHA256 = "35eff1ee2e3cd367c2edced7344d374bb28d73fab354d6c255c61d0723063871"
COMMIT = "27ded53d092fdcefcae41209805c6c3ff285b058"

CASES = {
    "glm": ((1, 0, 0, "f16"), (9, 0, 0, "f16"), (96, 1, 1, "f16"),
            (97, 1, 0, "f16"), (97, 1, 1, "f16")),
    "deepseek": ((1, 0, 0, "f16"), (17, 0, 0, "f16"), (97, 1, 1, "f16"),
                 (97, 1, 1, "q8_0")),
}


def digest(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def prepare_source(provided, work):
    if provided.is_file():
        if digest(provided) != ARCHIVE_SHA256:
            raise ValueError("Source archive SHA-256 does not match the pinned b12827 release")
        with tarfile.open(provided, "r:gz") as archive:
            archive.extractall(work, filter="data")
        source = work / "llama.cpp-b12827-mix-034de92"
    else:
        git_marker = provided / ".git"
        if git_marker.exists():
            commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=provided, text=True).strip()
            changes = subprocess.check_output(["git", "status", "--porcelain"], cwd=provided, text=True)
            if commit != COMMIT or changes:
                raise ValueError(f"Source checkout must be clean at {COMMIT}")
        source = work / "llama-source"
        shutil.copytree(provided, source, ignore=shutil.ignore_patterns(".git", "build", "__pycache__"))
    receipt = json.loads((HERE / "source-sha256.json").read_text())
    for name, expected in receipt.items():
        path = source / name
        if not path.is_file() or digest(path) != expected:
            raise ValueError(f"Source SHA-256 mismatch for {name}; use the pinned b12827 source")
    subprocess.run(["git", "apply", "--check", PATCH], cwd=source, check=True)
    subprocess.run(["git", "apply", PATCH], cwd=source, check=True)
    return source


def run_logged(command, log):
    with log.open("w") as stream:
        result = subprocess.run(command, stdout=stream, stderr=subprocess.STDOUT)
    if result.returncode:
        print(log.read_text(errors="replace"), file=sys.stderr)
        result.check_returncode()


def run(source, jobs):
    with tempfile.TemporaryDirectory(prefix="native-dfly2-") as directory:
        work = Path(directory)
        source = prepare_source(source, work)
        build = work / "build"
        print("Building the pinned patched CPU source", flush=True)
        run_logged(["cmake", "-S", HERE, "-B", build, "-D", f"LLAMA_SOURCE_DIR={source}",
                    "-D", "CMAKE_BUILD_TYPE=Release"], work / "configure.log")
        run_logged(["cmake", "--build", build, "--config", "Release", "--target", "native_dfly2",
                    "--parallel", str(jobs)], work / "build.log")
        binary = build / "bin/native_dfly2"

        # Use the upstream GGUF tensor reader and writer. Its top-level initializer
        # also imports model-card support, which requires unrelated dependencies.
        gguf = ModuleType("gguf")
        gguf.__path__ = [str(source / "gguf-py/gguf")]
        sys.modules["gguf"] = gguf

        from fixtures import make_fixtures
        from reference import compare

        for family, cases in CASES.items():
            target, draft = make_fixtures(work, family)
            for length, slot, flash, cache in cases:
                output = work / "trace.json"
                run_logged([binary, family, target, draft, str(length), str(slot), str(flash), cache, output],
                           work / "native.log")
                compare(family, target, draft, json.loads(output.read_text()))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path, help="Pinned release archive or clean source directory")
    parser.add_argument("--jobs", type=int, default=min(8, os.cpu_count() or 1))
    args = parser.parse_args()
    if args.jobs < 1:
        parser.error("--jobs must be positive")
    source = args.source.resolve()
    if not source.exists():
        parser.error("The pinned source path does not exist")
    if digest(PATCH) != PATCH_SHA256:
        parser.error("The repository DFly2 patch SHA-256 does not match the test pin")
    try:
        import numpy
    except ImportError:
        parser.error("Install NumPy into the Python environment before running this offline test")
    try:
        run(source, args.jobs)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
