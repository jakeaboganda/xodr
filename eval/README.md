# eval

Writes about 11,000 OpenDRIVE maps per seed, loads each with the crate,
and reports what went wrong.

```sh
sh eval/run.sh 1 2 3
```

Each seed takes about four minutes on 16 cores and writes
`target/eval/SEED/report.txt`. Set `ESMINI_BIN` to the `bin` folder of an
esmini release to compare points with esmini's road manager too.

## The maps

| Family | Maps | What it is |
| --- | --- | --- |
| `geom` | 800 | One road with a random plan view, profiles, lane offset and sections |
| `extreme` | 300 | One road at a limit: far from the origin, tight radii, 20 km long, 400 geometries, 200 sections, 30 lanes a side |
| `chain` | 300 | Roads linked end to end, some laid backwards, some closed in a ring |
| `junction` | 300 | Three to five arms, with a connecting road for each turn |
| `grid` | 40 | A grid of such junctions |
| `features` | 400 | A road with objects, signals, road marks and lane records |
| `sweep` | about 4,700 | One attribute of a valid map set to NaN, inf, 1e308, junk and so on |
| `mutant` | 4,000 | Random edits of `tests/data` and of the maps above |
| `xml` | 42 | Encodings, DTDs, entity bombs, deep nesting, huge counts |

`manifest.jsonl` records what each map should do: its roads, for the
reference, and the lane-graph edges between its driving lanes.

## What it checks

- A map that should load does. None panics, crashes, or takes over 60 s.
- Lanes, the lane graph, the surface mesh and the object mesh hold their
  invariants: finite points, symmetric edges, no holes.
- Queries agree with each other: `road_position` then `road_point` gives
  the point back, and `nearest_lane` finds a lane at its own midpoint.
- Points on roads and at lane centres match `geom.py`, which computes them
  from the spec's formulas and shares no code with the crate.
- The lane graph has the edges the generator laid.

## Files

- `gen.py` writes the maps and the manifest.
- `geom.py` is the reference.
- `src/main.rs` is `xodr-eval`, which loads each map and writes a line of
  results.
- `esmini.py` asks esmini for the same points.
- `run.py` runs both in parallel and restarts them past a crash or a hang.
- `analyze.py` writes the report.
