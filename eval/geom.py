"""Reference line, profiles and lane centres from the OpenDRIVE formulas.

Shares no code with the crate or esmini. A road is a dict, as gen.py
writes it to the manifest.
"""

import bisect
import math


def poly(c, x):
    a, b, cc, d = c
    return a + x * (b + x * (cc + x * d))


def dpoly(c, x):
    _, b, cc, d = c
    return b + x * (2 * cc + x * 3 * d)


def _simpson(f, a, b, n):
    n += n % 2
    h = (b - a) / n
    total = f(a) + f(b)
    for i in range(1, n):
        total += f(a + i * h) * (4 if i % 2 else 2)
    return total * h / 3


def _spiral_local(k0, k1, length, ds):
    """Pose at `ds` along a clothoid that starts at the origin heading +x."""
    rate = (k1 - k0) / length

    def theta(u):
        return k0 * u + 0.5 * rate * u * u

    n = max(32, int(abs(theta(ds)) * 40) + int(ds))
    x = _simpson(lambda u: math.cos(theta(u)), 0.0, ds, n)
    y = _simpson(lambda u: math.sin(theta(u)), 0.0, ds, n)
    return x, y, theta(ds)


def pp3_length(g, steps=2000):
    """Arc length of a paramPoly3 over its whole parameter range."""
    pmax = 1.0 if g["range"] == "normalized" else g["pmax"]
    return _simpson(
        lambda p: math.hypot(dpoly(g["u"], p), dpoly(g["v"], p)), 0.0, pmax, steps
    )


def _invert(params, lengths, s):
    """The parameter at arc length `s`, from a table of both."""
    i = min(max(bisect.bisect_right(lengths, s) - 1, 0), len(lengths) - 2)
    f = (s - lengths[i]) / (lengths[i + 1] - lengths[i])
    return params[i] + f * (params[i + 1] - params[i])


def pp3_table(g, steps=4000):
    """Arc length against p for a paramPoly3. `s` maps to `p` by arc length,
    as the crate and esmini read it, not in proportion."""
    pmax = 1.0 if g["range"] == "normalized" else g["pmax"]
    ps, ss = [0.0], [0.0]
    speed = lambda p: math.hypot(dpoly(g["u"], p), dpoly(g["v"], p))
    prev = speed(0.0)
    for i in range(1, steps + 1):
        p = pmax * i / steps
        cur = speed(p)
        ss.append(ss[-1] + 0.5 * (prev + cur) * (p - ps[-1]))
        ps.append(p)
        prev = cur
    return ps, ss


def poly3_table(g, steps=4000):
    """Arc length against u for a poly3, for inverting s to u."""
    umax = g["umax"]
    us, ss = [0.0], [0.0]
    prev = math.hypot(1.0, dpoly(g["v"], 0.0))
    for i in range(1, steps + 1):
        u = umax * i / steps
        cur = math.hypot(1.0, dpoly(g["v"], u))
        ss.append(ss[-1] + 0.5 * (prev + cur) * (u - us[-1]))
        us.append(u)
        prev = cur
    return us, ss


def local_pose(g, ds):
    """Pose at `ds` along one geometry record, in its own start frame."""
    kind = g["kind"]
    if kind == "line":
        return ds, 0.0, 0.0
    if kind == "arc":
        k = g["k"]
        return math.sin(k * ds) / k, (1 - math.cos(k * ds)) / k, k * ds
    if kind == "spiral":
        return _spiral_local(g["k0"], g["k1"], g["length"], ds)
    if kind == "pp3":
        ps, ss = g.get("_ptable") or g.setdefault("_ptable", pp3_table(g))
        p = _invert(ps, ss, ds / g["length"] * ss[-1])
        return (
            poly(g["u"], p),
            poly(g["v"], p),
            math.atan2(dpoly(g["v"], p), dpoly(g["u"], p)),
        )
    if kind == "poly3":
        us, ss = g.get("_table") or g.setdefault("_table", poly3_table(g))
        u = _invert(us, ss, ds)
        return u, poly(g["v"], u), math.atan(dpoly(g["v"], u))
    raise ValueError(kind)


def record_pose(g, ds):
    lx, ly, lh = local_pose(g, ds)
    c, s = math.cos(g["hdg"]), math.sin(g["hdg"])
    return g["x"] + c * lx - s * ly, g["y"] + s * lx + c * ly, g["hdg"] + lh


def ref_pose(road, s):
    """(x, y, heading) of the reference line at `s`."""
    geoms = road["geoms"]
    i = max(bisect.bisect_right([g["s"] for g in geoms], s) - 1, 0)
    g = geoms[i]
    return record_pose(g, min(max(s - g["s"], 0.0), g["length"]))


def active(records, s):
    """The cubic in force at `s`, evaluated there. 0 before the first."""
    hit = None
    for r in records:
        if r["s"] <= s:
            hit = r
    return poly(hit["c"], s - hit["s"]) if hit else 0.0


def section_at(road, s):
    hit = 0
    for i, sec in enumerate(road["sections"]):
        if sec["s"] <= s:
            hit = i
    return hit


def lane_width(lane, ds):
    hit = lane["widths"][0]
    for w in lane["widths"]:
        if w["s"] <= ds:
            hit = w
    return poly(hit["c"], ds - hit["s"])


def lane_center_t(road, section, lane_id, s):
    """`t` of a lane's center at `s`, from the lane offset and the widths."""
    sec = road["sections"][section]
    ds = s - sec["s"]
    side = sec["left"] if lane_id > 0 else sec["right"]
    t = 0.0
    for lane in sorted(side, key=lambda l: abs(l["id"])):
        w = lane_width(lane, ds)
        if lane["id"] == lane_id:
            t += w / 2
            break
        t += w
    sign = 1.0 if lane_id > 0 else -1.0
    return active(road.get("offsets", []), s) + sign * t


def surface_point(road, s, t):
    """The point at (s, t), with `t` measured in the banked cross-section."""
    x, y, h = ref_pose(road, s)
    roll = active(road.get("supers", []), s)
    z = active(road.get("elevs", []), s)
    plan = t * math.cos(roll)
    return x - math.sin(h) * plan, y + math.cos(h) * plan, z + t * math.sin(roll)
