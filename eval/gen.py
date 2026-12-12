# /// script
# requires-python = ">=3.12"
# ///
"""Writes the test maps and a manifest that says what each should do.

usage: uv run eval/gen.py OUT_DIR SEED [FIXTURE.xodr ...]

The fixtures are what the mutants start from, beside the generated maps.

Every map is a function of the seed. Families:
  geom      one road, random plan view, profiles and lane sections
  extreme   one road pushed at a limit: far from the origin, tight, long ...
  chain     roads linked end to end, some of them running backwards
  junction  arms around a junction with a connecting road per turn
  grid      a grid of such junctions
  features  a geom road with objects, signals, marks and lane records
  sweep     one attribute of a base map set to a hostile value
  xml       documents that stress the XML layer
  mutant    random edits of the fixtures and of the maps above
"""

import copy
import json
import math
import random
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import geom

DRIVING = "driving"
EDGE_TYPES = [
    "driving", "shoulder", "sidewalk", "border", "biking", "parking", "median",
    "restricted", "none", "curb", "stop", "entry", "exit", "onRamp", "offRamp",
    "walking", "bus", "taxi", "hov", "slipLane", "shared", "connectingRamp",
]


class Num:
    """How one file writes its numbers."""

    def __init__(self, rng):
        self.style = rng.choice(["repr", "repr", "repr", "sci", "general"])

    def __call__(self, v):
        if isinstance(v, int):
            return str(v)
        if self.style == "sci":
            return "%.16e" % v
        if self.style == "general":
            return "%.17G" % v
        return repr(float(v))


# ---------------------------------------------------------------- plan view


def random_record(rng, kind, scale=1.0, tight=1.0):
    radius = lambda: rng.uniform(15, 500) * tight
    sign = lambda: rng.choice([-1, 1])
    if kind == "line":
        return {"kind": kind, "length": rng.uniform(5, 150) * scale}
    if kind == "arc":
        r = radius()
        return {"kind": kind, "k": sign() / r,
                "length": min(rng.uniform(5, 150) * scale, r * rng.uniform(0.2, 3.0))}
    if kind == "spiral":
        k0 = rng.choice([0.0, sign() / radius()])
        k1 = rng.choice([0.0, sign() / radius()])
        if k0 == k1:
            k1 = sign() / radius()
        return {"kind": kind, "k0": k0, "k1": k1,
                "length": rng.uniform(10, 120) * scale}
    if kind == "pp3":
        chord = rng.uniform(10, 120) * scale
        even = rng.random() < 0.5
        bend = 0.03 if even else 1.0
        u = [0.0, chord * (1 if even else rng.uniform(0.8, 1.2)),
             chord * rng.uniform(-0.2, 0.2) * bend, chord * rng.uniform(-0.1, 0.1) * bend]
        v = [0.0, 0.0, chord * rng.uniform(-0.3, 0.3) * (0.3 if even else 1),
             chord * rng.uniform(-0.2, 0.2) * (0.3 if even else 1)]
        g = {"kind": kind, "u": u, "v": v, "range": "normalized"}
        g["length"] = geom.pp3_length(g)
        if rng.random() < 0.4:
            pmax = g["length"]
            g["range"], g["pmax"] = "arcLength", pmax
            g["u"] = [c / pmax ** i for i, c in enumerate(u)]
            g["v"] = [c / pmax ** i for i, c in enumerate(v)]
        return g
    if kind == "poly3":
        umax = rng.uniform(10, 80) * scale
        g = {"kind": kind, "umax": umax,
             "v": [0.0, 0.0, rng.uniform(-0.6, 0.6) / umax, rng.uniform(-0.6, 0.6) / umax ** 2]}
        g["length"] = geom.poly3_table(g)[1][-1]
        return g
    raise ValueError(kind)


def chain_records(records, x=0.0, y=0.0, hdg=0.0):
    """Places each record where the one before it ends. Returns the end pose."""
    s = 0.0
    for g in records:
        g.update(s=s, x=x, y=y, hdg=hdg)
        x, y, hdg = geom.record_pose(g, g["length"])
        s += g["length"]
    return x, y, hdg, s


# -------------------------------------------------------------------- lanes


def width_cubic(rng, span, base=None, allow_zero=True):
    w0 = base if base is not None else rng.uniform(2.0, 4.5)
    shape = rng.random()
    if shape < 0.55 or span < 1.0:
        return [w0, 0.0, 0.0, 0.0]
    if shape < 0.7:
        w1 = rng.uniform(2.0, 4.5)
        return [w0, (w1 - w0) / span, 0.0, 0.0]
    w1 = rng.uniform(2.0, 4.5)
    if allow_zero and rng.random() < 0.4:
        w0, w1 = rng.choice([(0.0, w1), (w0, 0.0)])
    d = w1 - w0
    return [w0, 0.0, 3 * d / span ** 2, -2 * d / span ** 3]


def make_lane(rng, lane_id, kind, span, n_widths=1, width=None):
    if width is not None:
        return {"id": lane_id, "type": kind, "widths": [{"s": 0.0, "c": [width, 0.0, 0.0, 0.0]}],
                "pred": None, "succ": None}
    widths = []
    for i in range(n_widths):
        at = span * i / n_widths
        widths.append({"s": at, "c": width_cubic(rng, span / n_widths, width, i == 0 and n_widths == 1)})
    return {"id": lane_id, "type": kind, "widths": widths, "pred": None, "succ": None}


def make_sections(rng, length, n_sections, max_side=3, edge_types=EDGE_TYPES, all_driving=False):
    cuts = sorted(rng.uniform(0.1, 0.9) * length for _ in range(n_sections - 1))
    starts = [0.0] + cuts
    sections = []
    for i, s in enumerate(starts):
        span = (starts[i + 1] if i + 1 < len(starts) else length) - s
        n_left, n_right = rng.randint(0, max_side), rng.randint(0, max_side)
        if n_left + n_right == 0:
            n_right = 1
        sec = {"s": s, "left": [], "right": []}
        for side, n, sign in (("left", n_left, 1), ("right", n_right, -1)):
            for k in range(1, n + 1):
                kind = DRIVING
                if not all_driving and k == n and rng.random() < 0.6:
                    kind = rng.choice(edge_types)
                sec[side].append(make_lane(rng, sign * k, kind, span, rng.choice([1, 1, 1, 2])))
        sections.append(sec)
    link_sections(sections)
    return sections


def link_sections(sections):
    for a, b in zip(sections, sections[1:]):
        ids = {l["id"] for l in b["left"] + b["right"]}
        for lane in a["left"] + a["right"]:
            if lane["id"] in ids:
                lane["succ"] = lane["id"]
        ids = {l["id"] for l in a["left"] + a["right"]}
        for lane in b["left"] + b["right"]:
            if lane["id"] in ids:
                lane["pred"] = lane["id"]


def profile(rng, length, n, amplitude, slope):
    """`n` cubics along the road, each starting where the last one got to.

    No cubic moves faster than `slope` on average, so a short span can't
    hold a cliff.
    """
    cuts = [0.0] + [length * (i + rng.uniform(-0.25, 0.25)) / n for i in range(1, n)]
    out, value, grade = [], rng.uniform(-amplitude, amplitude), 0.0
    for i, s in enumerate(cuts):
        span = (cuts[i + 1] if i + 1 < len(cuts) else length) - s
        reach = min(slope * span, 2 * amplitude)
        target = max(-amplitude, min(amplitude, value + rng.uniform(-reach, reach)))
        end_grade = rng.uniform(-1, 1) * min(slope, amplitude / span)
        d = target - value
        c = [value, grade, (3 * d - (2 * grade + end_grade) * span) / span ** 2,
             (-2 * d + (grade + end_grade) * span) / span ** 3]
        out.append({"s": s, "c": c})
        value, grade = target, end_grade
    return out


# ---------------------------------------------------------------------- XML


def cubic_attrs(num, c):
    return 'a="%s" b="%s" c="%s" d="%s"' % tuple(num(v) for v in c)


def geometry_xml(num, g):
    head = '<geometry s="%s" x="%s" y="%s" hdg="%s" length="%s">' % (
        num(g["s"]), num(g["x"]), num(g["y"]), num(g["hdg"]), num(g["length"]))
    kind = g["kind"]
    if kind == "line":
        body = "<line/>"
    elif kind == "arc":
        body = '<arc curvature="%s"/>' % num(g["k"])
    elif kind == "spiral":
        body = '<spiral curvStart="%s" curvEnd="%s"/>' % (num(g["k0"]), num(g["k1"]))
    elif kind == "pp3":
        body = '<paramPoly3 aU="%s" bU="%s" cU="%s" dU="%s" aV="%s" bV="%s" cV="%s" dV="%s" pRange="%s"/>' % (
            *(num(c) for c in g["u"]), *(num(c) for c in g["v"]), g["range"])
    else:
        body = "<poly3 %s/>" % cubic_attrs(num, g["v"])
    return head + body + "</geometry>"


def lane_xml(num, lane, center=False):
    out = ['<lane id="%d" type="%s" level="false">' % (lane["id"], lane["type"])]
    link = ""
    if lane.get("pred") is not None:
        link += '<predecessor id="%d"/>' % lane["pred"]
    if lane.get("succ") is not None:
        link += '<successor id="%d"/>' % lane["succ"]
    out.append("<link>%s</link>" % link)
    if not center:
        for w in lane["widths"]:
            out.append('<width sOffset="%s" %s/>' % (num(w["s"]), cubic_attrs(num, w["c"])))
    out.append(lane.get("extra", '<roadMark sOffset="0" type="solid" weight="standard" color="standard" width="0.13"/>'))
    out.append("</lane>")
    return "".join(out)


def link_xml(tag, link):
    if link is None:
        return ""
    kind, ident, contact = link
    contact = ' contactPoint="%s"' % contact if contact else ""
    return '<%s elementType="%s" elementId="%s"%s/>' % (tag, kind, ident, contact)


def road_xml(num, road):
    out = ['<road name="%s" length="%s" id="%s" junction="%s"%s>' % (
        road.get("name", ""), num(road["length"]), road["id"], road.get("junction", -1),
        ' rule="%s"' % road["rule"] if road.get("rule") else "")]
    out.append("<link>%s%s</link>" % (link_xml("predecessor", road.get("pred")),
                                     link_xml("successor", road.get("succ"))))
    out.append(road.get("type_xml", ""))
    out.append("<planView>%s</planView>" % "".join(geometry_xml(num, g) for g in road["geoms"]))
    out.append("<elevationProfile>%s</elevationProfile>" % "".join(
        '<elevation s="%s" %s/>' % (num(e["s"]), cubic_attrs(num, e["c"])) for e in road.get("elevs", [])))
    out.append("<lateralProfile>%s%s</lateralProfile>" % ("".join(
        '<superelevation s="%s" %s/>' % (num(e["s"]), cubic_attrs(num, e["c"])) for e in road.get("supers", [])),
        road.get("lateral_xml", "")))
    out.append("<lanes>")
    for e in road.get("offsets", []):
        out.append('<laneOffset s="%s" %s/>' % (num(e["s"]), cubic_attrs(num, e["c"])))
    for sec in road["sections"]:
        out.append('<laneSection s="%s">' % num(sec["s"]))
        if sec["left"]:
            out.append("<left>%s</left>" % "".join(
                lane_xml(num, l) for l in sorted(sec["left"], key=lambda l: -l["id"])))
        out.append("<center>%s</center>" % lane_xml(num, {"id": 0, "type": "none", "widths": []}, True))
        if sec["right"]:
            out.append("<right>%s</right>" % "".join(
                lane_xml(num, l) for l in sorted(sec["right"], key=lambda l: -l["id"])))
        out.append("</laneSection>")
    out.append("</lanes>")
    out.append(road.get("objects_xml", ""))
    out.append(road.get("signals_xml", ""))
    out.append("</road>")
    return "".join(out)


def junction_xml(j):
    out = ['<junction id="%s" name="j%s">' % (j["id"], j["id"])]
    for c in j["connections"]:
        out.append('<connection id="%d" incomingRoad="%s" connectingRoad="%s" contactPoint="%s">' % (
            c["id"], c["incoming"], c["connecting"], c["contact"]))
        out.extend('<laneLink from="%d" to="%d"/>' % pair for pair in c["links"])
        out.append("</connection>")
    out.append("</junction>")
    return "".join(out)


def document(num, roads, junctions=(), header_extra="", tail=""):
    return ('<?xml version="1.0" encoding="UTF-8"?>\n<OpenDRIVE>'
            '<header revMajor="1" revMinor="7" name="eval" version="1.00" date="2026-01-01"'
            ' north="0" south="0" east="0" west="0" vendor="xodr-eval">%s</header>%s%s%s</OpenDRIVE>\n' % (
                header_extra, "\n".join(road_xml(num, r) for r in roads),
                "".join(junction_xml(j) for j in junctions), tail))


def strip(road):
    """The road as the manifest keeps it: what geom.py needs, nothing else."""
    keep = ("id", "length", "geoms", "elevs", "supers", "offsets", "sections", "rule")
    out = {k: copy.deepcopy(road[k]) for k in keep if k in road}
    for g in out["geoms"]:
        for key in [k for k in g if k.startswith("_")]:
            del g[key]
    for sec in out["sections"]:
        for lane in sec["left"] + sec["right"]:
            lane.pop("extra", None)
    return out


# ----------------------------------------------------------------- families


def section_edges(road):
    """Lane-graph edges between a road's own sections, driving lanes only."""
    edges = []
    left_hand = road.get("rule") == "LHT"
    secs = road["sections"]
    for i in range(len(secs) - 1):
        nxt = {l["id"]: l for l in secs[i + 1]["left"] + secs[i + 1]["right"]}
        for lane in secs[i]["left"] + secs[i]["right"]:
            to = lane.get("succ")
            if to is None or lane["type"] != DRIVING or nxt[to]["type"] != DRIVING:
                continue
            a, b = [road["id"], i, lane["id"]], [road["id"], i + 1, to]
            with_s = (lane["id"] < 0) != left_hand
            edges.append([a, b] if with_s else [b, a])
    return edges


def single_road(rng, road_id=1, kinds=None, n_geoms=None, scale=1.0, tight=1.0, origin=(0.0, 0.0),
                n_sections=None, max_side=3, elev=(8.0, 0.08), bank=0.12, offset=1.5,
                all_driving=False):
    kinds = kinds or ["line", "arc", "spiral", "pp3", "poly3"]
    n = n_geoms or rng.randint(1, 6)
    records = [random_record(rng, rng.choice(kinds), scale, tight) for _ in range(n)]
    *_, length = chain_records(records, origin[0], origin[1], rng.uniform(-math.pi, math.pi))
    road = {"id": road_id, "length": length, "geoms": records}
    if rng.random() < 0.7 and elev[0] > 0:
        road["elevs"] = profile(rng, length, rng.randint(1, 4), elev[0], elev[1])
    if rng.random() < 0.4 and bank > 0:
        road["supers"] = profile(rng, length, rng.randint(1, 3), bank, bank / 40)
    if rng.random() < 0.4 and offset > 0:
        road["offsets"] = profile(rng, length, rng.randint(1, 3), offset, 0.02)
    if rng.random() < 0.1:
        road["rule"] = "LHT"
    road["sections"] = make_sections(rng, length, n_sections or rng.choice([1, 1, 2, 3, 4]),
                                     max_side, all_driving=all_driving)
    return road


def fam_geom(rng, i):
    kinds = [None, ["line"], ["arc"], ["spiral"], ["pp3"], ["poly3"], ["line", "arc"],
             ["line", "spiral", "arc"]][i % 8]
    road = single_road(rng, kinds=kinds)
    return document(Num(rng), [road]), {
        "roads": [strip(road)], "edges": section_edges(road), "analytic": True, "expect": "ok"}


EXTREMES = {
    "far_origin_1e4": dict(origin=(1.2e4, -3.4e4)),
    "far_origin_1e5": dict(origin=(4.5e5, 5.2e5)),
    "far_origin_utm": dict(origin=(6.9e5, 5.3e6)),
    "tight": dict(kinds=["arc", "spiral", "line"], tight=0.02, max_side=3),
    "tight_one_lane": dict(kinds=["arc"], tight=0.01, max_side=1),
    "long": dict(kinds=["line", "arc"], scale=150.0, n_geoms=3),
    "tiny": dict(scale=0.003),
    "short": dict(scale=0.05),
    "many_geoms": dict(n_geoms=400, scale=0.05),
    "many_sections": dict(n_sections=200, n_geoms=4),
    "many_lanes": dict(max_side=30, n_sections=1),
    "steep": dict(elev=(60.0, 1.5), bank=0.0),
    "banked": dict(bank=0.7, elev=(0.0, 0.0)),
    "shifted": dict(offset=40.0),
    "winding": dict(kinds=["spiral"], tight=0.05, n_geoms=6),
}


def fam_extreme(rng, i):
    name = list(EXTREMES)[i % len(EXTREMES)]
    opts = dict(EXTREMES[name])
    if name == "many_sections":
        opts["scale"] = 5.0
    road = single_road(rng, **opts)
    return document(Num(rng), [road]), {
        "roads": [strip(road)], "edges": section_edges(road), "analytic": True,
        "expect": "ok", "case": name}


def plain_lanes(rng, n_left, n_right, span, width=None):
    sec = {"s": 0.0, "left": [], "right": []}
    for k in range(1, n_left + 1):
        sec["left"].append(make_lane(rng, k, DRIVING, span, width=width or 3.5))
    for k in range(1, n_right + 1):
        sec["right"].append(make_lane(rng, -k, DRIVING, span, width=width or 3.5))
    return [sec]


def fam_chain(rng, i):
    n = rng.randint(2, 12)
    n_left, n_right = rng.randint(0, 3), rng.randint(1, 3)
    ring = rng.random() < 0.35
    roads, pose = [], (rng.uniform(-50, 50), rng.uniform(-50, 50), rng.uniform(-3, 3))
    radius = rng.uniform(30, 200) * rng.choice([-1, 1])
    for k in range(n):
        if ring:
            rec = {"kind": "arc", "k": 1 / radius, "length": abs(radius) * 2 * math.pi / n}
        else:
            rec = random_record(rng, rng.choice(["line", "arc", "spiral", "pp3"]))
        reverse = rng.random() < 0.4
        x, y, h, _ = chain_records([rec], *pose)
        if reverse:
            rec = backwards(rec)
            chain_records([rec], x, y, h + math.pi)
        road = {"id": k + 1, "length": rec["length"], "geoms": [rec], "reverse": reverse,
                "sections": plain_lanes(rng, n_right if reverse else n_left,
                                        n_left if reverse else n_right, rec["length"])}
        roads.append(road)
        pose = (x, y, h)
    edges = []
    pairs = list(zip(roads, roads[1:])) + ([(roads[-1], roads[0])] if ring and n > 2 else [])
    for a, b in pairs:
        a_end = "start" if a["reverse"] else "end"
        b_end = "end" if b["reverse"] else "start"
        a["pred" if a["reverse"] else "succ"] = ("road", b["id"], b_end)
        b["succ" if b["reverse"] else "pred"] = ("road", a["id"], a_end)
        for k in range(1, n_right + 1):
            la, lb = (k if a["reverse"] else -k), (k if b["reverse"] else -k)
            set_lane_link(a, la, "pred" if a["reverse"] else "succ", lb)
            set_lane_link(b, lb, "succ" if b["reverse"] else "pred", la)
            edges.append([[a["id"], 0, la], [b["id"], 0, lb]])
        for k in range(1, n_left + 1):
            la, lb = (-k if a["reverse"] else k), (-k if b["reverse"] else k)
            set_lane_link(a, la, "pred" if a["reverse"] else "succ", lb)
            set_lane_link(b, lb, "succ" if b["reverse"] else "pred", la)
            edges.append([[b["id"], 0, lb], [a["id"], 0, la]])
    return document(Num(rng), roads), {
        "roads": [strip(r) for r in roads], "edges": edges, "analytic": True, "expect": "ok",
        "ring": ring}


def backwards(rec):
    """The record that traces `rec`'s curve from its end to its start. A
    paramPoly3's is a Hermite cubic between its end poses, swapped."""
    kind = rec["kind"]
    if kind == "line":
        return {"kind": kind, "length": rec["length"]}
    if kind == "arc":
        return {"kind": kind, "k": -rec["k"], "length": rec["length"]}
    if kind == "spiral":
        return {"kind": kind, "k0": -rec["k1"], "k1": -rec["k0"], "length": rec["length"]}
    probe = dict(rec, x=0.0, y=0.0, hdg=0.0)
    ex, ey, eh = geom.record_pose(probe, rec["length"])
    pmax = 1.0 if rec["range"] == "normalized" else rec["pmax"]
    d0 = (geom.dpoly(rec["u"], 0.0) * pmax, geom.dpoly(rec["v"], 0.0) * pmax)
    d1 = (geom.dpoly(rec["u"], pmax) * pmax, geom.dpoly(rec["v"], pmax) * pmax)
    rot = lambda vx, vy: (math.cos(-eh - math.pi) * vx - math.sin(-eh - math.pi) * vy,
                          math.sin(-eh - math.pi) * vx + math.cos(-eh - math.pi) * vy)
    q = rot(-ex, -ey)
    t0, t1 = rot(-d1[0], -d1[1]), rot(-d0[0], -d0[1])
    u = [0.0, t0[0], 3 * q[0] - 2 * t0[0] - t1[0], -2 * q[0] + t0[0] + t1[0]]
    v = [0.0, t0[1], 3 * q[1] - 2 * t0[1] - t1[1], -2 * q[1] + t0[1] + t1[1]]
    g = {"kind": "pp3", "u": u, "v": v, "range": "normalized"}
    g["length"] = geom.pp3_length(g)
    return g


def set_lane_link(road, lane_id, which, to):
    sec = road["sections"][0 if which == "pred" else -1]
    for lane in sec["left"] + sec["right"]:
        if lane["id"] == lane_id:
            lane[which] = to


def hermite_record(p0, h0, p1, h1, pull=1.0):
    """A normalized paramPoly3 from pose 0 to pose 1."""
    c, s = math.cos(-h0), math.sin(-h0)
    dx, dy = p1[0] - p0[0], p1[1] - p0[1]
    q = (c * dx - s * dy, s * dx + c * dy)
    m = math.hypot(dx, dy) * pull
    t0, t1 = (m, 0.0), (m * math.cos(h1 - h0), m * math.sin(h1 - h0))
    u = [0.0, t0[0], 3 * q[0] - 2 * t0[0] - t1[0], -2 * q[0] + t0[0] + t1[0]]
    v = [0.0, t0[1], 3 * q[1] - 2 * t0[1] - t1[1], -2 * q[1] + t0[1] + t1[1]]
    g = {"kind": "pp3", "u": u, "v": v, "range": "normalized", "s": 0.0,
         "x": p0[0], "y": p0[1], "hdg": h0}
    g["length"] = geom.pp3_length(g)
    return g


def build_junction(rng, jid, arms, next_id, n, width):
    """Connecting roads for every turn between `arms`.

    An arm is (road, at_start, point, heading_away_from_the_junction).
    Returns the connecting roads, the junction and the expected edges.
    """
    roads, conns, edges = [], [], []
    for i, (road_a, a_start, pa, ha) in enumerate(arms):
        road_a["succ" if not a_start else "pred"] = ("junction", jid, None)
        for j, (road_b, b_start, pb, hb) in enumerate(arms):
            if i == j:
                continue
            rec = hermite_record(pa, ha + math.pi, pb, hb, rng.uniform(0.8, 1.3))
            cid = next_id + len(roads)
            a_contact, b_contact = ("start" if a_start else "end"), ("start" if b_start else "end")
            road = {"id": cid, "junction": jid, "length": rec["length"], "geoms": [rec],
                    "sections": plain_lanes(rng, 0, n, rec["length"], width),
                    "pred": ("road", road_a["id"], a_contact),
                    "succ": ("road", road_b["id"], b_contact)}
            links = []
            for k in range(1, n + 1):
                lane_in, lane_out = (k if a_start else -k), (-k if b_start else k)
                lane = road["sections"][0]["right"][k - 1]
                lane["pred"], lane["succ"] = lane_in, lane_out
                links.append((lane_in, -k))
                edges.append([[road_a["id"], len(road_a["sections"]) - 1 if not a_start else 0, lane_in],
                              [cid, 0, -k]])
                edges.append([[cid, 0, -k],
                              [road_b["id"], 0 if b_start else len(road_b["sections"]) - 1, lane_out]])
            conns.append({"id": len(conns), "incoming": road_a["id"], "connecting": cid,
                          "contact": "start", "links": links})
            roads.append(road)
    return roads, {"id": jid, "connections": conns}, edges


def fam_junction(rng, i):
    k = rng.randint(3, 5)
    n, width = rng.randint(1, 2), rng.uniform(3.0, 3.75)
    reach = rng.uniform(14, 26) + 4 * n
    center = (rng.uniform(-100, 100), rng.uniform(-100, 100))
    turn = rng.uniform(0, 2 * math.pi)
    arms, roads = [], []
    for a in range(k):
        heading = turn + 2 * math.pi * a / k + rng.uniform(-0.25, 0.25)
        point = (center[0] + reach * math.cos(heading), center[1] + reach * math.sin(heading))
        length = rng.uniform(20, 80)
        at_start = rng.random() < 0.6
        if at_start:
            rec = {"kind": "line", "length": length, "s": 0.0, "x": point[0], "y": point[1], "hdg": heading}
        else:
            rec = {"kind": "line", "length": length, "s": 0.0,
                   "x": point[0] + length * math.cos(heading), "y": point[1] + length * math.sin(heading),
                   "hdg": heading + math.pi}
        road = {"id": a + 1, "length": length, "geoms": [rec],
                "sections": plain_lanes(rng, n, n, length, width)}
        roads.append(road)
        arms.append((road, at_start, point, heading))
    connecting, junction, edges = build_junction(rng, 100, arms, 101, n, width)
    return document(Num(rng), roads + connecting, [junction]), {
        "roads": [strip(r) for r in roads + connecting], "edges": edges, "analytic": True,
        "expect": "ok"}


def fam_grid(rng, i):
    cols, rows = rng.randint(2, 6), rng.randint(2, 6)
    pitch, reach, n, width = rng.uniform(90, 160), 22.0, rng.randint(1, 2), 3.5
    roads, junctions, edges, arms = [], [], [], {}
    next_road = 1
    for cx in range(cols):
        for cy in range(rows):
            for dx, dy in ((1, 0), (0, 1)):
                if cx + dx >= cols or cy + dy >= rows:
                    continue
                heading = math.atan2(dy, dx)
                start = (cx * pitch + reach * dx, cy * pitch + reach * dy)
                length = pitch - 2 * reach
                rec = {"kind": "line", "length": length, "s": 0.0, "x": start[0], "y": start[1], "hdg": heading}
                road = {"id": next_road, "length": length, "geoms": [rec],
                        "sections": plain_lanes(rng, n, n, length, width)}
                next_road += 1
                roads.append(road)
                end = (start[0] + length * dx, start[1] + length * dy)
                arms.setdefault((cx, cy), []).append((road, True, start, heading))
                arms.setdefault((cx + dx, cy + dy), []).append((road, False, end, heading + math.pi))
    next_road = 10000
    for jid, node in enumerate(sorted(arms)):
        if len(arms[node]) < 2:
            continue
        connecting, junction, more = build_junction(rng, 500 + jid, arms[node], next_road, n, width)
        next_road += len(connecting)
        roads.extend(connecting)
        junctions.append(junction)
        edges.extend(more)
    return document(Num(rng), roads, junctions), {
        "roads": [strip(r) for r in roads], "edges": edges, "analytic": True, "expect": "ok",
        "size": [cols, rows]}


# ---------------------------------------------------------------- features


def decorate(rng, num, road):
    """Adds objects, signals and lane records. The road stays a valid one."""
    length = road["length"]
    at = lambda: num(rng.uniform(0, length))
    tee = lambda: num(rng.uniform(-9, 9))
    road["type_xml"] = "".join(
        '<type s="%s" type="%s" country="DE"><speed max="%s" unit="%s"/></type>' % (
            num(s), rng.choice(["town", "motorway", "rural", "lowSpeed", "pedestrian", "bicycle", "unknown"]),
            rng.choice(["50", "130", "no limit", "undefined", "30.5"]), rng.choice(["km/h", "mph", "m/s"]))
        for s in sorted([0.0] + [rng.uniform(0, length) for _ in range(rng.randint(0, 2))]))
    for sec in road["sections"]:
        for lane in sec["left"] + sec["right"]:
            extra = []
            for _ in range(rng.randint(0, 2)):
                mark = rng.choice(["solid", "broken", "solid solid", "solid broken", "broken solid",
                                   "broken broken", "botts dots", "grass", "curb", "edge", "none", "custom"])
                inner = ""
                roll = rng.random()
                if roll < 0.3:
                    inner = '<type name="t" width="0.15">%s</type>' % "".join(
                        '<line length="%s" space="%s" tOffset="%s" sOffset="%s" rule="%s" width="0.12" color="white"/>' % (
                            num(rng.uniform(0.5, 6)), num(rng.uniform(0, 9)), num(rng.uniform(-0.3, 0.3)),
                            num(rng.uniform(0, 3)), rng.choice(["no passing", "caution", "none"]))
                        for _ in range(rng.randint(1, 3)))
                elif roll < 0.4:
                    inner = "<explicit>%s</explicit>" % "".join(
                        '<line length="%s" tOffset="%s" sOffset="%s" rule="none" width="0.1"/>' % (
                            num(rng.uniform(0.5, 6)), num(rng.uniform(-0.3, 0.3)), num(rng.uniform(0, length)))
                        for _ in range(rng.randint(1, 4)))
                if rng.random() < 0.15:
                    inner += '<sway ds="0" a="0" b="0.01" c="0" d="0"/>'
                extra.append(
                    '<roadMark sOffset="%s" type="%s" weight="%s" color="%s" width="%s" laneChange="%s" height="0.01">%s</roadMark>' % (
                        num(rng.uniform(0, length / 4)), mark, rng.choice(["standard", "bold"]),
                        rng.choice(["standard", "white", "yellow", "blue", "green", "red", "orange", "violet", "black"]),
                        num(rng.uniform(0.05, 0.4)), rng.choice(["increase", "decrease", "both", "none"]), inner))
            if rng.random() < 0.3:
                extra.append('<material sOffset="0" surface="asphalt" friction="%s" roughness="0.015"/>' % num(rng.uniform(0.1, 1.2)))
            if rng.random() < 0.3:
                extra.append('<speed sOffset="%s" max="%s" unit="km/h"/>' % (num(rng.uniform(0, 5)), num(rng.uniform(10, 130))))
            if rng.random() < 0.2:
                extra.append('<access sOffset="0" rule="%s" restriction="%s"/>' % (
                    rng.choice(["allow", "deny"]), rng.choice(["bus", "trucks", "pedestrian", "bicycle", "none", "simulator"])))
            if rng.random() < 0.25:
                extra.append("".join('<height sOffset="%s" inner="%s" outer="%s"/>' % (
                    num(s), num(rng.uniform(0, 0.2)), num(rng.uniform(0, 0.2)))
                    for s in sorted(rng.uniform(0, 20) for _ in range(rng.randint(1, 3)))))
            if rng.random() < 0.1:
                extra.append('<rule sOffset="0" value="no stopping at any time"/>')
            lane["extra"] = "".join(extra)

    objects = []
    for k in range(rng.randint(0, 10)):
        shape = rng.random()
        body = ""
        attrs = 'length="%s" width="%s" height="%s"' % (num(rng.uniform(0.2, 8)), num(rng.uniform(0.2, 4)), num(rng.uniform(0, 5)))
        if shape < 0.2:
            attrs = 'radius="%s" height="%s"' % (num(rng.uniform(0.1, 3)), num(rng.uniform(0, 8)))
        elif shape < 0.45:
            corners = rng.randint(3, 8)
            if rng.random() < 0.5:
                pts = "".join('<cornerLocal u="%s" v="%s" z="%s" height="%s" id="%d"/>' % (
                    num(3 * math.cos(2 * math.pi * c / corners)), num(2 * math.sin(2 * math.pi * c / corners)),
                    num(rng.uniform(0, 0.3)), num(rng.uniform(0, 3)), c) for c in range(corners))
            else:
                base = rng.uniform(0, max(length - 8, 0.1))
                pts = "".join('<cornerRoad s="%s" t="%s" dz="0" height="%s" id="%d"/>' % (
                    num(base + 3 + 3 * math.cos(2 * math.pi * c / corners)), num(4 * math.sin(2 * math.pi * c / corners)),
                    num(rng.uniform(0, 3)), c) for c in range(corners))
            body = '<outlines><outline id="0" fillType="%s" outer="true" closed="%s" laneType="driving">%s</outline></outlines>' % (
                rng.choice(["grass", "concrete", "asphalt", "paint"]), rng.choice(["true", "false"]), pts)
            if rng.random() < 0.4:
                body += ('<markings><marking side="%s" weight="standard" width="0.1" color="white" zOffset="0.005" '
                         'spaceLength="%s" lineLength="%s" startOffset="0" stopOffset="0">'
                         '<cornerReference id="0"/><cornerReference id="1"/></marking></markings>') % (
                    rng.choice(["left", "right", "front", "rear"]), num(rng.uniform(0, 2)), num(rng.uniform(0.1, 2)))
        if rng.random() < 0.3:
            body += ('<repeat s="%s" length="%s" distance="%s" tStart="%s" tEnd="%s" heightStart="1" heightEnd="%s" '
                     'zOffsetStart="0" zOffsetEnd="0" widthStart="0.3" widthEnd="0.3" lengthStart="0.5" lengthEnd="0.5" '
                     'radiusStart="0.2" radiusEnd="0.2"/>') % (
                at(), num(rng.uniform(0, length)), num(rng.choice([0.0, rng.uniform(0.5, 20)])), tee(), tee(),
                num(rng.uniform(0.2, 3)))
        if rng.random() < 0.15:
            body += '<validity fromLane="-1" toLane="1"/>'
        if rng.random() < 0.1:
            body += '<parkingSpace access="all" restrictions="none"/>'
        if rng.random() < 0.1:
            body += '<material surface="concrete" friction="0.8" roughness="0.01"/>'
        objects.append(
            '<object id="o%d" type="%s" name="thing" s="%s" t="%s" zOffset="%s" hdg="%s" pitch="%s" roll="%s" '
            'orientation="%s" validLength="%s" dynamic="no" %s>%s</object>' % (
                k, rng.choice(["pole", "tree", "building", "barrier", "crosswalk", "parkingSpace", "obstacle",
                               "roadMark", "trafficIsland", "vegetation", "gantry", "none", "patch", "bike"]),
                at(), tee(), num(rng.uniform(-0.5, 2)), num(rng.uniform(-3.2, 3.2)),
                num(rng.uniform(-0.3, 0.3)), num(rng.uniform(-0.3, 0.3)), rng.choice(["+", "-", "none"]),
                num(rng.uniform(0, 20)), attrs, body))
    if rng.random() < 0.3:
        objects.append('<tunnel id="t1" name="tube" type="standard" s="%s" length="%s" lighting="0.5" daylight="0.2"/>' % (
            num(rng.uniform(0, length / 2)), num(rng.uniform(1, length))))
    if rng.random() < 0.3:
        objects.append('<bridge id="b1" name="span" type="%s" s="%s" length="%s"/>' % (
            rng.choice(["concrete", "steel", "brick", "wood"]), num(rng.uniform(0, length / 2)), num(rng.uniform(1, length))))
    if rng.random() < 0.2:
        objects.append('<objectReference id="o0" s="%s" t="%s" zOffset="0" validLength="5" orientation="+"/>' % (at(), tee()))
    road["objects_xml"] = "<objects>%s</objects>" % "".join(objects)

    signals = []
    for k in range(rng.randint(0, 8)):
        body = ""
        if rng.random() < 0.3:
            body += '<validity fromLane="%d" toLane="%d"/>' % (rng.randint(-3, 0), rng.randint(0, 3))
        if rng.random() < 0.2 and k:
            body += '<dependency id="s%d" type="limitline"/>' % rng.randrange(k)
        if rng.random() < 0.2 and k:
            body += '<reference elementType="signal" elementId="s%d" type="link"/>' % rng.randrange(k)
        if rng.random() < 0.1:
            body += '<positionInertial x="%s" y="%s" z="1" hdg="0.5" pitch="0" roll="0"/>' % (
                num(rng.uniform(-50, 50)), num(rng.uniform(-50, 50)))
        signals.append(
            '<signal id="s%d" name="sig" s="%s" t="%s" zOffset="%s" hOffset="%s" pitch="0" roll="0" orientation="%s" '
            'dynamic="%s" country="OpenDRIVE" type="%s" subtype="%s" value="%s" unit="km/h" height="0.6" width="0.6" '
            'text="">%s</signal>' % (
                k, at(), tee(), num(rng.uniform(0, 6)), num(rng.uniform(-3.2, 3.2)), rng.choice(["+", "-", "none"]),
                rng.choice(["yes", "no"]), rng.choice(["1000001", "274", "205", "206", "294", "-1", "none"]),
                rng.choice(["-1", "56", "none"]), num(rng.choice([-1.0, 30.0, 50.0, 120.0])), body))
    if signals and rng.random() < 0.3:
        signals.append('<signalReference id="s0" s="%s" t="%s" orientation="-"/>' % (at(), tee()))
    road["signals_xml"] = "<signals>%s</signals>" % "".join(signals)
    if rng.random() < 0.2:
        road["lateral_xml"] = "".join(
            '<shape s="%s" t="%s" a="%s" b="%s" c="0" d="0"/>' % (num(0.0), num(t), num(rng.uniform(-0.1, 0.1)), num(rng.uniform(-0.03, 0.03)))
            for t in (-6.0, 0.0, 6.0))
    elif rng.random() < 0.1:
        road["lateral_xml"] = '<crossfall side="both" s="0" a="0.02" b="0" c="0" d="0"/>'


def fam_features(rng, i):
    num = Num(rng)
    road = single_road(rng, kinds=["line", "arc", "spiral"])
    decorate(rng, num, road)
    tail = ""
    if rng.random() < 0.3 and "s0" in road["signals_xml"]:
        tail = '<controller id="c1" name="ctrl" sequence="0"><control signalId="s0" type="0"/></controller>'
    header = ""
    if rng.random() < 0.4:
        header = "<geoReference><![CDATA[+proj=utm +zone=32 +ellps=WGS84 +datum=WGS84 +units=m +no_defs]]></geoReference>"
    if rng.random() < 0.2:
        header += '<offset x="%s" y="%s" z="%s" hdg="%s"/>' % (
            num(rng.uniform(-1e3, 1e3)), num(rng.uniform(-1e3, 1e3)), num(rng.uniform(-10, 10)), num(rng.uniform(-3, 3)))
    return document(num, [road], header_extra=header, tail=tail), {
        "roads": [strip(road)], "edges": section_edges(road), "analytic": False, "expect": "ok"}


# ----------------------------------------------------------------- hostile

HOSTILE = ["NaN", "nan", "inf", "-inf", "INF", "1e308", "-1e308", "1e-320", "0", "-0.0", "-1", "-1e6",
           "1e9", "1e15", "", " ", "abc", "0x10", "1,5", " 3.5 ", "+2", "1e", ".", "9" * 400,
           "1" + "0" * 400, "true", "٣", "1_000"]


def fam_sweep(rng, bases):
    """One attribute of a base map at a time, set to each hostile value."""
    out = []
    for name, text in bases:
        root = ET.fromstring(text)
        slots = [(n, el, key) for n, el in enumerate(root.iter()) for key in el.attrib]
        slots = rng.sample(slots, min(len(slots), 250))
        for n, el, key in slots:
            for value in rng.sample(HOSTILE, 3):
                old = el.attrib[key]
                el.attrib[key] = value
                out.append(("%s_%s%d_%s_%d" % (name, el.tag, n, key, HOSTILE.index(value)),
                            ET.tostring(root, encoding="unicode"),
                            {"base": name, "element": el.tag, "attribute": key, "value": value, "was": old}))
                el.attrib[key] = old
    return out


MINIMAL_ROAD = ('<road name="" length="50" id="1" junction="-1"><planView><geometry s="0" x="0" y="0" hdg="0" '
                'length="50"><line/></geometry></planView><lanes><laneSection s="0"><center><lane id="0" type="none" '
                'level="false"/></center><right><lane id="-1" type="driving" level="false"><width sOffset="0" a="3.5" '
                'b="0" c="0" d="0"/></lane></right></laneSection></lanes></road>')


def fam_xml():
    road = MINIMAL_ROAD
    doc = lambda body, head='<?xml version="1.0"?>': "%s<OpenDRIVE><header revMajor=\"1\" revMinor=\"6\"/>%s</OpenDRIVE>" % (head, body)
    many = lambda n: "".join(road.replace('id="1"', 'id="%d"' % i).replace('y="0"', 'y="%d"' % (i * 10)) for i in range(n))
    laughs = ('<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY a "aaaaaaaaaa">'
              + "".join('<!ENTITY %s "%s">' % (chr(98 + i), ("&%s;" % chr(97 + i)) * 10) for i in range(9))
              + "]><OpenDRIVE><header name=\"&j;\"/>%s</OpenDRIVE>" % road)
    cases = {
        "plain": (doc(road), "ok"),
        "namespace_default": (doc(road).replace("<OpenDRIVE>", '<OpenDRIVE xmlns="http://code.asam.net/simulation/standard/opendrive_schema">'), "ok"),
        "namespace_xsi": (doc(road).replace("<OpenDRIVE>", '<OpenDRIVE xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance" xsi:noNamespaceSchemaLocation="opendrive.xsd">'), "ok"),
        "bom": ("﻿" + doc(road), "ok"),
        "crlf": (doc(road).replace(">", ">\r\n"), "ok"),
        "comments": (doc(road).replace("><", "><!-- c --><"), "ok"),
        "leading_space": ("\n\n  " + doc(road, ""), "ok"),
        "no_declaration": (doc(road, ""), "ok"),
        "no_header": ("<OpenDRIVE>%s</OpenDRIVE>" % road, "ok"),
        "single_quotes": (doc(road).replace('"', "'"), "ok"),
        "doctype": (doc(road, '<?xml version="1.0"?><!DOCTYPE OpenDRIVE>'), "ok"),
        "processing_instruction": (doc("<?pi here?>" + road), "ok"),
        "text_between": (doc("stray text" + road + "more"), "ok"),
        "unknown_elements": (doc("<mystery a='1'><deep/></mystery>" + road + "<userData code='x' value='y'/>"), "ok"),
        "padded_numbers": (doc(road.replace('"50"', '" 50 "').replace('"3.5"', '"\t3.5\n"')), "any"),
        "plus_numbers": (doc(road.replace('"50"', '"+50"').replace('"3.5"', '"+3.5"')), "ok"),
        "exponent_numbers": (doc(road.replace('"50"', '"5E1"').replace('"3.5"', '"35e-1"')), "ok"),
        "comma_decimal": (doc(road.replace('"3.5"', '"3,5"')), "any"),
        "upper_tags": (doc(road).upper().replace("<?XML", "<?xml").replace("VERSION=", "version="), "any"),
        "wrong_root": (doc(road).replace("OpenDRIVE", "OpenScenario"), "error"),
        "nested_root": (doc(doc(road, "")), "any"),
        "two_roots": (doc(road) + doc(road, ""), "error"),
        "truncated": (doc(road)[:-40], "error"),
        "empty": ("", "error"),
        "nul_bytes": (doc(road).replace("<planView>", "<planView>\x00"), "error"),
        "billion_laughs": (laughs, "any"),
        "external_entity": ('<?xml version="1.0"?><!DOCTYPE x [<!ENTITY e SYSTEM "file:///etc/passwd">]>'
                            '<OpenDRIVE><header name="&e;"/>%s</OpenDRIVE>' % road, "any"),
        "deep_nesting": (doc("<a>" * 5000 + "</a>" * 5000 + road), "any"),
        "deep_userdata": (doc(road.replace("<planView>", "<userData>" * 300 + "</userData>" * 300 + "<planView>")), "any"),
        "huge_attribute": (doc(road.replace('name=""', 'name="%s"' % ("x" * 5_000_000))), "ok"),
        "roads_2000": (doc(many(2000)), "ok"),
        "roads_duplicate_ids": (doc(road * 50), "any"),
        "geometries_20000": (doc(road.replace("</planView>", '<geometry s="50" x="50" y="0" hdg="0" length="0.001"><line/></geometry>' * 20000 + "</planView>")), "any"),
        "sections_20000": (doc(road.replace("</lanes>", "".join('<laneSection s="%s"><center><lane id="0" type="none"/></center><right><lane id="-1" type="driving"><width sOffset="0" a="3" b="0" c="0" d="0"/></lane></right></laneSection>' % (0.002 * i) for i in range(1, 20000)) + "</lanes>")), "any"),
        "lanes_3000": (doc(road.replace("</right>", "".join('<lane id="%d" type="driving"><width sOffset="0" a="0.01" b="0" c="0" d="0"/></lane>' % -i for i in range(2, 3000)) + "</right>")), "any"),
        "widths_50000": (doc(road.replace("</lane></right>", '<width sOffset="1" a="3" b="0" c="0" d="0"/>' * 50000 + "</lane></right>")), "any"),
        "objects_repeat_bomb": (doc(road.replace("</road>", '<objects><object id="1" s="0" t="0" length="1" width="1" height="1"><repeat s="0" length="50" distance="1e-9" tStart="0" tEnd="0" heightStart="1" heightEnd="1" zOffsetStart="0" zOffsetEnd="0"/></object></objects></road>')), "any"),
        "self_link": (doc(road.replace("<planView>", '<link><predecessor elementType="road" elementId="1" contactPoint="end"/><successor elementType="road" elementId="1" contactPoint="start"/></link><planView>').replace('<width', '<link><predecessor id="-1"/><successor id="-1"/></link><width')), "ok"),
        "junction_cycle": (doc(road + '<junction id="1" name=""><connection id="0" incomingRoad="1" connectingRoad="1" contactPoint="start"><laneLink from="-1" to="-1"/></connection></junction>'), "any"),
        "include_self": (doc('<include file="xml_include_self.xodr"/>' + road), "any"),
        "include_escape": (doc('<include file="../../../../../../etc/passwd"/>' + road), "any"),
        "utf16": (('<?xml version="1.0" encoding="UTF-16"?><OpenDRIVE><header/>%s</OpenDRIVE>'
                   % road).encode("utf-16"), "any"),
    }
    return cases


def mutate(rng, text, pool):
    """Random edits of a map: some to the tree, some to the bytes."""
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return text
    nodes = list(root.iter())
    parents = {child: parent for parent in nodes for child in parent}
    for _ in range(rng.choice([1, 1, 2, 3, 5, 12])):
        nodes = list(root.iter())
        parents = {child: parent for parent in nodes for child in parent}
        el = rng.choice(nodes)
        op = rng.choice(["value", "value", "value", "scale", "scale", "delete_attr", "delete", "duplicate",
                         "move", "shuffle", "swap_attr", "empty", "graft"])
        if op == "value" and el.attrib:
            el.attrib[rng.choice(list(el.attrib))] = rng.choice(HOSTILE)
        elif op == "scale" and el.attrib:
            key = rng.choice(list(el.attrib))
            try:
                el.attrib[key] = repr(float(el.attrib[key]) * rng.choice([-1, 0, 0.5, 2, 10, 1e3, 1e-3, 1e6, -1e-6]) + rng.choice([0, 0, 1, -1, 1e-9]))
            except ValueError:
                el.attrib[key] = rng.choice(["-1", "0", "1", "2", "999", "start", "end", "road", "junction", "+", "-"])
        elif op == "delete_attr" and el.attrib:
            del el.attrib[rng.choice(list(el.attrib))]
        elif op == "delete" and el in parents:
            parents[el].remove(el)
            nodes = list(root.iter())
            parents = {child: parent for parent in nodes for child in parent}
        elif op == "duplicate" and el in parents:
            for _ in range(rng.choice([1, 1, 2, 30])):
                parents[el].append(copy.deepcopy(el))
        elif op == "move" and el in parents:
            target = rng.choice(nodes)
            if target is not el and el not in list(target.iter()) and target not in list(el.iter()):
                parents[el].remove(el)
                target.append(el)
            nodes = list(root.iter())
            parents = {child: parent for parent in nodes for child in parent}
        elif op == "shuffle" and len(el):
            kids = list(el)
            rng.shuffle(kids)
            el[:] = kids
        elif op == "swap_attr" and len(el.attrib) > 1:
            a, b = rng.sample(list(el.attrib), 2)
            el.attrib[a], el.attrib[b] = el.attrib[b], el.attrib[a]
        elif op == "empty":
            el[:] = []
        elif op == "graft" and pool:
            try:
                donor = ET.fromstring(rng.choice(pool))
                el.append(copy.deepcopy(rng.choice(list(donor.iter()))))
            except ET.ParseError:
                pass
    out = ET.tostring(root, encoding="unicode")
    if rng.random() < 0.04:
        out = out[: rng.randrange(len(out))]
    return out


# --------------------------------------------------------------------- main

COUNTS = {"geom": 800, "extreme": 300, "chain": 300, "junction": 300, "grid": 40, "features": 400}
FAMILIES = {"geom": fam_geom, "extreme": fam_extreme, "chain": fam_chain, "junction": fam_junction,
            "grid": fam_grid, "features": fam_features}
MUTANTS = 4000


def main():
    out = Path(sys.argv[1])
    seed = int(sys.argv[2])
    fixtures = [Path(p) for p in sys.argv[3:]]
    out.mkdir(parents=True, exist_ok=True)
    manifest = open(out / "manifest.jsonl", "w")
    valid_texts = []

    def emit(name, text, family, meta):
        path = out / (name + ".xodr")
        if isinstance(text, bytes):
            path.write_bytes(text)
        else:
            path.write_text(text, encoding="utf-8", errors="surrogatepass")
        manifest.write(json.dumps({"file": str(path.resolve()), "family": family, **meta}) + "\n")

    for family, make in FAMILIES.items():
        for i in range(COUNTS[family]):
            rng = random.Random("%s/%d/%d" % (family, seed, i))
            text, meta = make(rng, i)
            emit("%s_%04d" % (family, i), text, family, meta)
            if i < 60:
                valid_texts.append(("%s_%04d" % (family, i), text))

    rng = random.Random("sweep/%d" % seed)
    bases = [valid_texts[k] for k in (0, 7)] + [t for t in valid_texts if t[0].startswith("junction")][:1] \
        + [t for t in valid_texts if t[0].startswith("features")][2:6]
    for name, text, meta in fam_sweep(rng, bases):
        emit("sweep_" + name, text, "sweep", {"expect": "any", **meta})

    for name, (text, expect) in fam_xml().items():
        emit("xml_" + name, text, "xml", {"expect": expect})

    rng = random.Random("mutant/%d" % seed)
    pool = [(p.name, p.read_text(errors="replace")) for p in fixtures if p.stat().st_size < 400_000]
    pool += valid_texts
    texts = [t for _, t in pool]
    for i in range(MUTANTS):
        name, text = rng.choice(pool)
        emit("mutant_%04d" % i, mutate(rng, text, texts), "mutant", {"expect": "any", "base": name})
    manifest.close()


if __name__ == "__main__":
    main()
