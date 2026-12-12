# /// script
# requires-python = ">=3.12"
# ///
"""Scores a run: status against expectation, invariants, the reference in
geom.py, esmini's answers, and the lane graph the generator expects.

usage: uv run eval/analyze.py MAPS_DIR
"""

import collections
import json
import math
import sys
from pathlib import Path

import geom

maps = Path(sys.argv[1])
manifest = {m["file"]: m for m in map(json.loads, open(maps / "manifest.jsonl"))}
results = {r["file"]: r for r in map(json.loads, open(maps / "results.jsonl"))}
esmini = {r["file"]: r for r in map(json.loads, open(maps / "esmini.jsonl"))} if (maps / "esmini.jsonl").exists() else {}
short = lambda f: Path(f).name
VALID = ("geom", "extreme", "chain", "junction", "grid", "features")
"""Families of maps that should load clean."""


def dist(a, b):
    return math.sqrt(sum((x - y) ** 2 for x, y in zip(a, b)))


def pct(values, q):
    values = sorted(values)
    return values[min(int(len(values) * q), len(values) - 1)] if values else float("nan")


print("== status by family")
table = collections.defaultdict(collections.Counter)
for f, m in manifest.items():
    table[m["family"]][results.get(f, {"status": "missing"})["status"]] += 1
for fam, c in sorted(table.items()):
    print(f"  {fam:9} {sum(c.values()):5}  " + "  ".join(f"{k}={v}" for k, v in sorted(c.items())))

print("\n== against expectation")
for f, m in manifest.items():
    r = results.get(f, {"status": "missing"})
    want = m["expect"]
    if (want == "ok" and r["status"] != "ok") or (want == "error" and r["status"] != "error"):
        print(f"  {short(f)}: expected {want}, got {r['status']} {r.get('error', r.get('panic', r.get('phase', '')))}"[:230])

for bad in ("panic", "hang", "crash"):
    hits = [r for r in results.values() if r["status"] == bad]
    print(f"\n== {bad}: {len(hits)}")
    groups = collections.defaultdict(list)
    for r in hits:
        m = manifest[r["file"]]
        key = (r.get("phase", "?"), (r.get("panic") or "")[:150],
               f"{m.get('element', '')}@{m.get('attribute', '')}={m.get('value', '')}" if m["family"] == "sweep" else m["family"])
        groups[key].append(short(r["file"]))
    for key, files in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        print(f"  {len(files):4}  {key}  e.g. {files[0]}")

print("\n== invariants broken, by family (maps, then first example)")
inv = collections.defaultdict(lambda: collections.defaultdict(list))
for f, r in results.items():
    for code in r.get("violation_counts", {}):
        inv[code][manifest[f]["family"]].append(r)
for code, fams in sorted(inv.items()):
    print(f"  {code}: " + ", ".join(f"{fam}={len(rs)}" for fam, rs in sorted(fams.items())))
    for fam, rs in sorted(fams.items()):
        if fam in VALID + ("xml",):
            r = rs[0]
            v = next(v for v in r["violations"] if v.startswith(code))
            print(f"      {fam}: {short(r['file'])} {manifest[r['file']].get('case', '')}: {v[:170]}")

print("\n== slowest ok maps (load + mesh + queries, ms)")
timed = sorted(((r["load_ms"] + r.get("mesh", {}).get("ms", 0) + r.get("query_ms", 0), r) for r in results.values() if r["status"] == "ok"), key=lambda x: -x[0])
for t, r in timed[:12]:
    print(f"  {t:8.0f}  load {r['load_ms']:.0f} mesh {r.get('mesh', {}).get('ms', 0):.0f} query {r.get('query_ms', 0):.0f}  lanes {r['lanes']}  {short(r['file'])}")

print("\n== geometry: crate vs analytic reference vs esmini (metres)")
rows = collections.defaultdict(lambda: collections.defaultdict(list))
worst = collections.defaultdict(lambda: (0.0, ""))


def note(group, column, value, where):
    rows[group][column].append(value)
    if value > worst[(group, column)][0]:
        worst[(group, column)] = (value, where)


for f, r in results.items():
    m = manifest[f]
    if r["status"] != "ok" or m["family"] not in VALID:
        continue
    group = m["family"] + (":" + m["case"] if "case" in m else "")
    if m["family"] == "geom":
        kinds = sorted({g["kind"] for road in m["roads"] for g in road["geoms"]})
        group += ":" + ("+".join(kinds) if len(kinds) < 3 else "mixed")
        if any(g.get("range") == "arcLength" for road in m["roads"] for g in road["geoms"]) and kinds == ["pp3"]:
            group += "(arcLength)"
    roads = {str(road["id"]): road for road in m["roads"]}
    e = esmini.get(f)
    e_ok = e is not None and e.get("status") == "ok"
    if esmini and not e_ok:
        rows[group]["esmini_failed"].append(1)
    for k, s in enumerate(r.get("road_samples", [])):
        road = roads[s["road"]]
        where = f"{short(f)} road {s['road']} s={s['s']:.3f} t={s['t']}"
        note(group, "length", abs(s["len"] - road["length"]), where)
        if m["analytic"]:
            ref = geom.surface_point(road, s["s"], s["t"])
            note(group, "road xy/ref", dist(s["p"][:2], ref[:2]), where)
            note(group, "road z/ref", abs(s["p"][2] - ref[2]), where)
        if e_ok and e["road"][k][0] >= 0:
            es = e["road"][k]
            note(group, "road xy/esmini", dist(s["p"][:2], es[1:3]), where)
            note(group, "road z/esmini", abs(s["p"][2] - es[3]), where)
            if m["analytic"]:
                note(group, "esmini xy/ref", dist(es[1:3], ref[:2]), where)
    for k, s in enumerate(r.get("queries", {}).get("lane_samples", [])):
        road = roads[s["road"]]
        where = f"{short(f)} road {s['road']} lane {s['lane']} s={s['s']:.3f}"
        note(group, "lane mid", s["mid_off"], where)
        if m["analytic"]:
            t = geom.lane_center_t(road, geom.section_at(road, s["s"]), s["lane"], s["s"])
            ref = geom.surface_point(road, s["s"], t)
            note(group, "lane xy/ref", dist(s["p"][:2], ref[:2]), where)
            note(group, "lane z/ref", abs(s["p"][2] - ref[2]), where)
        if e_ok and e["lane"][k][0] >= 0:
            es = e["lane"][k]
            note(group, "lane xy/esmini", dist(s["p"][:2], es[1:3]), where)
columns = ["length", "road xy/ref", "road z/ref", "lane xy/ref", "lane z/ref", "lane mid", "road xy/esmini", "road z/esmini", "lane xy/esmini", "esmini xy/ref"]
print("  each cell: p99 / max")
print("  " + "group".ljust(30) + "".join(c.rjust(20) for c in columns) + "  esmini_failed")
for group in sorted(rows):
    cells = "".join((f"{pct(rows[group][c], 0.99):.2g}/{max(rows[group][c]):.2g}" if rows[group][c] else "-").rjust(20) for c in columns)
    print("  " + group.ljust(30) + cells + f"  {len(rows[group]['esmini_failed'])}")
print("\n  worst case per column:")
for (group, column), (value, where) in sorted(worst.items(), key=lambda kv: -kv[1][0]):
    if value > 0.02 and "esmini xy/ref" != column:
        print(f"    {value:10.4g}  {group} {column}: {where}")

print("\n== lane graph against the generator's expected edges (driving lanes)")
for fam in VALID:
    n = bad = missing = extra = 0
    examples = []
    for f, r in results.items():
        m = manifest[f]
        if m["family"] != fam or r["status"] != "ok":
            continue
        n += 1
        want = {(tuple(map(str, a)), tuple(map(str, b))) for a, b in m["edges"]}
        got = set()
        for a, b in r.get("graph", {}).get("edges", []):
            if a and b and a[3] == "driving" and b[3] == "driving":
                got.add((tuple(map(str, a[:3])), tuple(map(str, b[:3]))))
        if want != got:
            bad += 1
            missing += len(want - got)
            extra += len(got - want)
            if len(examples) < 3:
                examples.append(f"{short(f)} missing {sorted(want - got)[:2]} extra {sorted(got - want)[:2]}")
    print(f"  {fam:9} maps {n:4}  differing {bad:4}  missing edges {missing}  extra edges {extra}")
    for e in examples:
        print("      " + e[:240])

print("\n== warnings raised on maps that should be clean")
warn = collections.defaultdict(collections.Counter)
for f, r in results.items():
    if manifest[f]["family"] in ("geom", "extreme", "chain", "junction", "grid") and r["status"] == "ok":
        for k in r["warnings"]:
            warn[manifest[f]["family"]][k] += 1
for fam, c in sorted(warn.items()):
    print(f"  {fam}: {dict(c)}")
