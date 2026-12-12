# /// script
# requires-python = ">=3.12"
# ///
"""Runs xodr-eval, then esmini if ESMINI_BIN is set, over every map in a
manifest, and writes results.jsonl and esmini.jsonl beside it.

usage: uv run eval/run.py MAPS_DIR [JOBS]

Each chunk runs under a supervisor that restarts it past a map that
crashes or stalls, and records which map it was.
"""

import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).parent
EVALUATOR = HERE.parent / "target/release/xodr-eval"
ESMINI = os.environ.get("ESMINI_BIN")
COMPARED = {"geom", "extreme", "chain", "junction", "grid", "features"}
"""Families whose points esmini is asked for."""
STALL_SECONDS = 90
HANG_EXIT = 125
"""xodr-eval's exit code once it has written a hang itself."""
MEMORY = "--as=6000000000"


def lines(path):
    return sum(1 for _ in open(path)) if path.exists() else 0


def supervise(command, out, names):
    """Runs `command + [start]` until `out` has a line for every name."""
    while (done := lines(out)) < len(names):
        proc = subprocess.Popen(["prlimit", MEMORY, *command, str(done)],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        last, seen = time.time(), done
        while proc.poll() is None:
            time.sleep(0.5)
            if (now := lines(out)) != seen:
                last, seen = time.time(), now
            elif time.time() - last > STALL_SECONDS:
                proc.kill()
                proc.wait()
        done = lines(out)
        if done < len(names) and proc.returncode not in (0, HANG_EXIT):
            status = "hang" if proc.returncode == -9 else "crash"
            with open(out, "a") as f:
                f.write(json.dumps({"file": names[done], "status": status, "code": proc.returncode}) + "\n")


def chunk(job):
    work, n, files, family = job
    listing, out = work / f"{n}.list", work / f"{n}.jsonl"
    listing.write_text("\n".join(files) + "\n")
    supervise([str(EVALUATOR), str(listing), str(out)], out, files)
    if not ESMINI:
        return
    compared, names = work / f"{n}.compared.jsonl", []
    with open(compared, "w") as f:
        for line in open(out):
            rec = json.loads(line)
            if rec["status"] == "ok" and family[rec["file"]] in COMPARED:
                f.write(line)
                names.append(rec["file"])
    supervise([sys.executable, str(HERE / "esmini.py"), str(compared), str(work / f"{n}.esmini.jsonl")],
              work / f"{n}.esmini.jsonl", names)


def main():
    maps = Path(sys.argv[1]).resolve()
    jobs = int(sys.argv[2]) if len(sys.argv) > 2 else os.cpu_count()
    manifest = [json.loads(line) for line in open(maps / "manifest.jsonl")]
    family = {m["file"]: m["family"] for m in manifest}
    files = [m["file"] for m in manifest]
    work = maps / "work"
    work.mkdir(exist_ok=True)
    for p in work.iterdir():
        p.unlink()
    started = time.time()
    with ThreadPoolExecutor(jobs) as pool:
        list(pool.map(chunk, [(work, n, files[n::jobs], family) for n in range(jobs)]))
    for name in ("results", "esmini"):
        suffix = ".jsonl" if name == "results" else ".esmini.jsonl"
        with open(maps / f"{name}.jsonl", "w") as f:
            for n in range(jobs):
                part = work / f"{n}{suffix}"
                if part.exists():
                    f.write(part.read_text())
    print(f"{len(files)} maps in {time.time() - started:.0f} s")


main()
