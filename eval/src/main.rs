//! Loads each map named in a list file and writes one JSON line per map:
//! how it loaded, which invariants broke, the lane graph, and sample points
//! for `analyze.py` to compare against the reference and esmini.
//!
//! Usage: `xodr-eval LIST OUT.jsonl [START]`
//!
//! A map that takes longer than [`HANG_SECONDS`] is written as
//! a hang, and the process exits with [`HANG_EXIT`] so `run.py` restarts it
//! past that map.

use std::collections::BTreeMap;
use std::io::Write;
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::Mutex;
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use serde_json::{json, Value};
use xodr::{
    LanePosition, LaneProvenance, LaneType, Layer, LayerPolicy, Mesh, Point, Provenance,
    RoadNetwork, RoadPosition,
};

const HANG_SECONDS: u64 = 60;
const HANG_EXIT: i32 = 125;
/// Lanes queried per map, spread evenly over its lanes.
const LANES_QUERIED: usize = 150;
/// Roads sampled per map, spread evenly over its roads.
const ROADS_SAMPLED: usize = 30;
/// Lane-graph edges written per map.
const EDGES_WRITTEN: usize = 4000;

static PHASE: Mutex<&str> = Mutex::new("load");
static MAP: Mutex<String> = Mutex::new(String::new());
static PANIC: Mutex<Option<String>> = Mutex::new(None);
static STARTED: AtomicU64 = AtomicU64::new(0);

fn phase(name: &'static str) {
    *PHASE.lock().unwrap() = name;
}

fn now() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_secs()
}

fn ms(since: Instant) -> f64 {
    since.elapsed().as_secs_f64() * 1e3
}

/// The invariants one map broke: a count of each, and the first few in full.
#[derive(Default)]
struct Report {
    violations: Vec<String>,
    counts: BTreeMap<String, usize>,
}

impl Report {
    fn fail(&mut self, code: &str, detail: String) {
        let n = self.counts.entry(code.to_string()).or_default();
        *n += 1;
        if *n <= 3 {
            self.violations.push(format!("{code}: {detail}"));
        }
    }
}

fn pt(p: Point) -> Value {
    json!([p.x, p.y, p.z])
}

fn xy_dist(a: Point, b: Point) -> f32 {
    (a.x - b.x).hypot(a.y - b.y)
}

/// Checks each lane's shape and the lane graph's edges. Returns the edges,
/// each lane named by road, section, `<lane id>` and type.
fn check_lanes(net: &RoadNetwork, prov: &Provenance, r: &mut Report) -> Value {
    if prov.lanes.len() != net.lanes().len() {
        r.fail(
            "provenance_count",
            format!("{} records, {} lanes", prov.lanes.len(), net.lanes().len()),
        );
    }
    for lane in net.lanes() {
        let id = lane.id.0;
        let points = lane.center.points();
        if points.len() < 2 {
            r.fail("few_points", format!("lane {id}: {}", points.len()));
        }
        if points.iter().any(|p| !p.is_finite()) {
            r.fail("nonfinite_point", format!("lane {id}"));
        }
        if lane.center.tangents().iter().any(|t| !t.is_finite()) {
            r.fail("nonfinite_tangent", format!("lane {id}"));
        }
        let len = lane.center.length();
        if !(len.is_finite() && len > 0.0) {
            r.fail("bad_length", format!("lane {id}: {len}"));
        }
        if !(lane.width.is_finite() && lane.width >= 0.0) {
            r.fail("bad_width", format!("lane {id}: {}", lane.width));
        }
        if lane.widths.iter().any(|w| !(w.is_finite() && *w >= 0.0)) {
            r.fail("bad_widths", format!("lane {id}"));
        }
        if !lane.widths.is_empty() && lane.widths.len() != points.len() {
            r.fail("widths_len", format!("lane {id}"));
        }
        if lane.bank.iter().any(|b| !b.is_finite()) {
            r.fail("bad_bank", format!("lane {id}"));
        }
        if !lane.bank.is_empty() && lane.bank.len() != points.len() {
            r.fail("bank_len", format!("lane {id}"));
        }
        if net.lane(lane.id).map(|l| l.id) != Some(lane.id) {
            r.fail("lane_lookup", format!("lane {id}"));
        }
        let edges = [&lane.successors, &lane.predecessors, &lane.neighbors];
        for other in edges.into_iter().flatten() {
            if net.lane(*other).is_none() {
                r.fail("dangling_edge", format!("lane {id} -> {}", other.0));
            }
        }
        for next in &lane.successors {
            if net
                .lane(*next)
                .is_some_and(|n| !n.predecessors.contains(&lane.id))
            {
                r.fail("asymmetric_edge", format!("{id} -> {}", next.0));
            }
        }
        for prev in &lane.predecessors {
            if net
                .lane(*prev)
                .is_some_and(|p| !p.successors.contains(&lane.id))
            {
                r.fail("asymmetric_edge", format!("{id} <- {}", prev.0));
            }
        }
    }
    let records: BTreeMap<usize, &LaneProvenance> =
        prov.lanes.iter().map(|p| (p.lane.0, p)).collect();
    let name = |id: usize| {
        records.get(&id).map(|p| {
            let kind = net.lane(p.lane).map_or("", |l| l.kind.as_str());
            json!([p.road_id, p.section, p.od_id, kind])
        })
    };
    let edges: Vec<Value> = net
        .lanes()
        .iter()
        .flat_map(|l| l.successors.iter().map(move |n| (l.id.0, n.0)))
        .take(EDGES_WRITTEN)
        .map(|(a, b)| json!([name(a), name(b)]))
        .collect();
    json!({ "edges": edges })
}

/// Checks the surface mesh and the object mesh.
fn check_mesh(net: &RoadNetwork, r: &mut Report) -> (Value, Mesh) {
    let start = Instant::now();
    let mesh = net.surface_mesh();
    let took = ms(start);
    let permanent = net.lanes().iter().any(|l| l.layer == Layer::Permanent);
    match mesh.validate() {
        Ok(()) => {}
        Err(xodr::MeshError::Empty) if !permanent => {}
        Err(e) => r.fail("mesh_invalid", format!("{e:?}")),
    }
    if mesh.normals.len() != mesh.vertices.len() {
        r.fail("mesh_normals_len", String::new());
    }
    if mesh.normals.iter().any(|n| !n.is_finite()) {
        r.fail("mesh_normal_nonfinite", String::new());
    }
    if mesh.normals.iter().any(|n| n.z < -1e-3) {
        r.fail("mesh_normal_down", String::new());
    }
    for span in &mesh.lanes {
        if span.vertices.end as usize > mesh.vertices.len()
            || span.indices.end as usize > mesh.indices.len()
            || net.lane(span.lane).is_none()
        {
            r.fail("mesh_span", format!("lane {}", span.lane.0));
        }
    }
    phase("mesh/objects");
    let objects = net.object_mesh();
    if objects.vertices.iter().any(|v| !v.is_finite()) {
        r.fail("object_mesh_nonfinite", String::new());
    }
    if objects
        .indices
        .iter()
        .any(|i| *i as usize >= objects.vertices.len())
    {
        r.fail("object_mesh_index", String::new());
    }
    let out = json!({
        "ms": took,
        "vertices": mesh.vertices.len(),
        "triangles": mesh.indices.len() / 3,
        "object_vertices": objects.vertices.len(),
    });
    (out, mesh)
}

/// Queries the network at each sampled lane's midpoint and checks that the
/// answers agree. Returns the lane centres it found, for the second reader.
fn check_queries(net: &RoadNetwork, prov: &Provenance, mesh: &Mesh, r: &mut Report) -> Value {
    phase("queries/sampler");
    let sampler = mesh.sampler();
    let records: BTreeMap<usize, &LaneProvenance> =
        prov.lanes.iter().map(|p| (p.lane.0, p)).collect();
    let stride = net.lanes().len().div_ceil(LANES_QUERIED).max(1);
    let mut samples = Vec::new();
    for lane in net.lanes().iter().step_by(stride) {
        let id = lane.id.0;
        let len = lane.center.length();
        if !(len.is_finite() && len > 0.0) {
            continue;
        }
        let mid = lane.center.point_at(len * 0.5);
        if !mid.is_finite() {
            r.fail("mid_nonfinite", format!("lane {id}"));
            continue;
        }
        let pose = lane.center.pose_at(len * 0.5);
        if !(pose.position.is_finite() && pose.heading.is_finite()) {
            r.fail("pose_nonfinite", format!("lane {id}"));
        }
        let sample = lane.sample_at(len * 0.5);
        if !(sample.up.is_finite() && sample.point.is_finite()) {
            r.fail("sample_nonfinite", format!("lane {id}"));
        }
        let back = lane.center.project(mid);
        if back.point.distance_to(mid) > 0.01 {
            r.fail(
                "project_roundtrip",
                format!("lane {id}: {} m", back.point.distance_to(mid)),
            );
        }
        let drivable = lane.kind == LaneType::Driving && lane.layer == Layer::Permanent;
        if drivable {
            phase("queries/nearest_lane");
            match net.nearest_lane_with(mid, LayerPolicy::PermanentOnly) {
                None => r.fail("nearest_none", format!("lane {id}")),
                Some((_, p)) if p.point.distance_to(mid) > 0.05 => r.fail(
                    "nearest_far",
                    format!("lane {id}: {} m off its midpoint", p.point.distance_to(mid)),
                ),
                Some(_) => {}
            }
        }
        if lane.layer == Layer::Permanent && lane.width_at(len * 0.5) > 0.3 {
            phase("queries/height_at");
            match sampler.height_at(mid.x, mid.y) {
                None => r.fail("mesh_hole", format!("lane {id} at {mid:?}")),
                Some((z, n)) if !(z.is_finite() && n.is_finite()) => {
                    r.fail("height_nonfinite", format!("lane {id}"))
                }
                Some((z, _)) if z < mid.z - 0.05 => {
                    r.fail("mesh_below_lane", format!("lane {id}: {z} < {}", mid.z))
                }
                Some(_) => {}
            }
        }
        if !net.roads().is_empty() {
            phase("queries/road_position");
            match net.road_position(mid).map(|at| (at, net.road_point(at))) {
                None => r.fail("road_position_none", format!("lane {id}")),
                Some((at, None)) => r.fail("road_point_none", format!("lane {id}: {at:?}")),
                Some((at, Some(p))) if xy_dist(p, mid) > 0.05 => r.fail(
                    "road_roundtrip",
                    format!("lane {id}: {} m off at {at:?}", xy_dist(p, mid)),
                ),
                Some(_) => {}
            }
            phase("queries/road_position_on");
            let here = net
                .road_lane(lane.id)
                .and_then(|on| net.road_position_on(on.road, mid))
                .map(|at| LanePosition {
                    lane: lane.id,
                    s: at.s,
                    offset: 0.0,
                });
            if net.road_lane(lane.id).is_none() {
                r.fail("road_lane_none", format!("lane {id}"));
            }
            if let Some((here, p)) = here.and_then(|h| Some((h, net.lane_point(h)?))) {
                if !p.is_finite() {
                    r.fail("lane_point_nonfinite", format!("lane {id}"));
                }
                if let Some(rec) = records.get(&id).filter(|p| p.layer == Layer::Permanent) {
                    samples.push(json!({
                        "road": rec.road_id, "lane": rec.od_id, "s": here.s,
                        "p": pt(p), "mid_off": p.distance_to(mid),
                    }));
                }
                phase("queries/advance");
                for step in [5.0, -5.0, 25.0] {
                    for a in net.advance(here, step) {
                        let end = a.position();
                        if !(end.s.is_finite() && end.offset.is_finite()) {
                            r.fail("advance_nonfinite", format!("lane {id}"));
                        } else if net.lane(end.lane).is_none() {
                            r.fail("advance_lane", format!("lane {id}"));
                        }
                    }
                }
                phase("queries/left_right");
                let _ = (net.left_of(here), net.right_of(here));
                let _ = (net.may_change_left(here), net.may_change_right(here));
            }
            phase("queries/lane_position");
            if let Some(lp) = net.lane_position(mid) {
                if net.lane(lp.lane).is_none() || !lp.s.is_finite() || !lp.offset.is_finite() {
                    r.fail("lane_position_bad", format!("lane {id}: {lp:?}"));
                }
            }
        }
        let next = lane.successors.first().and_then(|n| net.lane(*n));
        if let Some(next) = next.filter(|n| drivable && n.kind == LaneType::Driving) {
            phase("queries/route");
            let to = next.center.point_at(next.center.length() * 0.5);
            if net
                .route(mid, to)
                .is_some_and(|path| path.iter().any(|p| !p.is_finite()))
            {
                r.fail("route_nonfinite", format!("lane {id}"));
            }
        }
    }
    json!({ "lane_samples": samples })
}

/// Samples each sampled road at fixed `s` and `t`, and puts each query to
/// points off the map. Returns the samples, for the second reader.
fn check_roads(net: &RoadNetwork, r: &mut Report) -> Value {
    phase("roads/road_point");
    let mut out = Vec::new();
    let stride = net.roads().len().div_ceil(ROADS_SAMPLED).max(1);
    for road in net.roads().iter().step_by(stride) {
        let (id, len) = (road.od_id(), road.length());
        if !(len.is_finite() && len > 0.0) {
            r.fail("road_length", format!("road {id}: {len}"));
            continue;
        }
        if net.road_by_od_id(id).is_none() {
            r.fail("road_lookup", id.to_string());
        }
        for f in [0.0, 0.03, 0.25, 0.5, 0.77, 0.97, 1.0] {
            for t in [0.0, 2.5, -2.5] {
                let s = len * f;
                let at = RoadPosition {
                    road: road.id(),
                    s,
                    t,
                };
                match net.road_point(at) {
                    None => r.fail("road_point_none", format!("road {id} s {s}")),
                    Some(p) if !p.is_finite() => {
                        r.fail("road_point_nonfinite", format!("road {id} s {s}"))
                    }
                    Some(p) => {
                        out.push(json!({"road": id, "s": s, "t": t, "p": pt(p), "len": len}))
                    }
                }
            }
        }
        for s in [f64::NAN, f64::INFINITY, -1.0, len + 1.0] {
            let at = RoadPosition {
                road: road.id(),
                s,
                t: 0.0,
            };
            if net.road_point(at).is_some_and(|p| !p.is_finite()) {
                r.fail("road_point_nonfinite", format!("road {id} s {s}"));
            }
        }
    }
    let origin = Point::new(0.0, 0.0, 0.0);
    for far in [
        Point::new(f32::NAN, 0.0, 0.0),
        Point::new(f32::INFINITY, 0.0, 0.0),
        Point::new(1e30, -1e30, 0.0),
        origin,
    ] {
        phase("roads/far_nearest_lane");
        let _ = net.nearest_lane(far);
        phase("roads/far_road_position");
        let _ = net.road_position(far);
        phase("roads/far_lane_position");
        let _ = net.lane_position(far);
        phase("roads/far_route");
        let _ = net.route(far, origin);
        let _ = net.sample_near(far);
    }
    Value::Array(out)
}

/// Runs one check, turning a panic into the map's status.
fn guarded<T>(out: &mut Value, name: &'static str, check: impl FnOnce() -> T) -> Option<T> {
    phase(name);
    catch_unwind(AssertUnwindSafe(check))
        .map_err(|_| {
            out["status"] = json!("panic");
            out["phase"] = json!(*PHASE.lock().unwrap());
            out["panic"] = json!(PANIC.lock().unwrap().take());
        })
        .ok()
}

fn evaluate(path: &str) -> Value {
    let mut out = json!({"file": path, "status": "ok"});
    let start = Instant::now();
    let loaded = guarded(&mut out, "load", || xodr::load_file_with_provenance(path));
    out["load_ms"] = json!(ms(start));
    let (net, prov) = match loaded {
        None => return out,
        Some(Err(e)) => {
            out["status"] = json!("error");
            out["error"] = json!(e.to_string());
            return out;
        }
        Some(Ok(pair)) => pair,
    };
    let mut warnings: BTreeMap<String, usize> = BTreeMap::new();
    for w in &prov.warnings {
        let name = format!("{w:?}");
        let kind = name.split(|c: char| !c.is_alphanumeric()).next().unwrap();
        *warnings.entry(kind.to_string()).or_default() += 1;
    }
    out["warnings"] = json!(warnings);
    out["roads"] = json!(net.roads().len());
    out["lanes"] = json!(net.lanes().len());

    let mut r = Report::default();
    if let Some(v) = guarded(&mut out, "lanes", || check_lanes(&net, &prov, &mut r)) {
        out["graph"] = v;
    }
    let mut mesh = Mesh::default();
    if let Some((v, m)) = guarded(&mut out, "mesh", || check_mesh(&net, &mut r)) {
        out["mesh"] = v;
        mesh = m;
    }
    let start = Instant::now();
    if let Some(v) = guarded(&mut out, "queries", || {
        check_queries(&net, &prov, &mesh, &mut r)
    }) {
        out["queries"] = v;
    }
    if let Some(v) = guarded(&mut out, "roads", || check_roads(&net, &mut r)) {
        out["road_samples"] = v;
    }
    out["query_ms"] = json!(ms(start));
    out["violations"] = json!(r.violations);
    out["violation_counts"] = json!(r.counts);
    out
}

fn append(path: &str, line: &Value) {
    let mut file = std::fs::OpenOptions::new()
        .create(true)
        .append(true)
        .open(path)
        .expect("open the output");
    writeln!(file, "{line}").expect("write the output");
}

fn main() {
    let args: Vec<String> = std::env::args().collect();
    let [_, list, out, rest @ ..] = &args[..] else {
        eprintln!("usage: xodr-eval LIST OUT.jsonl [START]");
        std::process::exit(2);
    };
    let start: usize = rest.first().map_or(0, |s| s.parse().expect("START"));
    let list = std::fs::read_to_string(list).expect("read the list");

    STARTED.store(now(), Ordering::Relaxed);
    std::panic::set_hook(Box::new(|info| {
        *PANIC.lock().unwrap() = Some(info.to_string());
    }));
    let watched = out.clone();
    std::thread::spawn(move || loop {
        std::thread::sleep(Duration::from_secs(1));
        if now().saturating_sub(STARTED.load(Ordering::Relaxed)) > HANG_SECONDS {
            let line = json!({
                "file": *MAP.lock().unwrap(),
                "status": "hang",
                "phase": *PHASE.lock().unwrap(),
            });
            append(&watched, &line);
            std::process::exit(HANG_EXIT);
        }
    });

    for (i, path) in list.lines().filter(|l| !l.is_empty()).enumerate() {
        if i < start {
            continue;
        }
        *MAP.lock().unwrap() = path.to_string();
        STARTED.store(now(), Ordering::Relaxed);
        append(out, &evaluate(path));
    }
}
