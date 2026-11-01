"""Apply an edited pattern JSON to the live garment in place, without ImportPatternJSON.

ImportPatternJSON replaces the whole garment and drops what the JSON cannot hold (fabrics,
arrangement, elastic, graphics...). Most fit and grading edits only move corner points, and
CLO's MovePatternPoint does that in place: seams stay attached and follow their edges.
This module compares a target JSON with the live export, plans those moves, and runs them.

Verified CLO behaviour (2026.1, see docs/CAPABILITIES.md in the projects folder):
- MovePatternPoint(piece, i, x, y) takes absolute mm; i counts corner points only, in export order.
- Curve points of an edge follow its corners, keeping the curve's shape (modelled here as the
  similarity transform that maps the edge's old endpoints to its new ones).
- A move that leaves the outline crossing itself makes CLO open a modal dialog and stop
  answering. Every intermediate outline is checked here before its move is sent.

What it does not do (reported as "unsupported", nothing is changed unless allow_partial):
pieces added or removed, a changed number of edges or curve points, curve shapes that corner
moves cannot produce, changed internal lines, seams sewn between different edges.
"""

from __future__ import annotations

import json
import math
import os

TOL = 0.5          # mm: corner positions closer than this count as equal
CURVE_TOL = 1.5    # mm: allowed gap between predicted and target curve points
MIN_EDGE = 1.0     # mm: shorter edges count as degenerate

Point = tuple[float, float]
Line = list[tuple[str, Point]]


# ------------------------------------------------------------------ geometry
def _bezier(p0, p1, p2, p3, n):
    out = []
    for k in range(n + 1):
        t = k / n
        a, b, c, d = (1 - t) ** 3, 3 * (1 - t) ** 2 * t, 3 * (1 - t) * t * t, t ** 3
        out.append((a * p0[0] + b * p1[0] + c * p2[0] + d * p3[0], a * p0[1] + b * p1[1] + c * p2[1] + d * p3[1]))
    return out


def _catmull_rom(pts, n):
    ext = [(2 * pts[0][0] - pts[1][0], 2 * pts[0][1] - pts[1][1])] + list(pts) + \
          [(2 * pts[-1][0] - pts[-2][0], 2 * pts[-1][1] - pts[-2][1])]
    out = [pts[0]]
    for i in range(1, len(ext) - 2):
        p0, p1, p2, p3 = ext[i - 1], ext[i], ext[i + 1], ext[i + 2]

        def tj(ti, a, b):
            return ti + max(math.dist(a, b), 1e-6)
        t0 = 0.0
        t1 = tj(t0, p0, p1)
        t2 = tj(t1, p1, p2)
        t3 = tj(t2, p2, p3)
        for k in range(1, n + 1):
            t = t1 + (t2 - t1) * k / n

            def lerp(a, b, ta, tb):
                w = (t - ta) / (tb - ta)
                return (a[0] + w * (b[0] - a[0]), a[1] + w * (b[1] - a[1]))
            a1, a2, a3 = lerp(p0, p1, t0, t1), lerp(p1, p2, t1, t2), lerp(p2, p3, t2, t3)
            b1, b2 = lerp(a1, a2, t0, t2), lerp(a2, a3, t1, t3)
            out.append(lerp(b1, b2, t1, t2))
    return out


def sample(line: Line, n: int = 10) -> list[Point]:
    xy = [p for _, p in line]
    if len(xy) == 2:
        return xy
    if len(xy) == 4 and any(t == "Bezier Curve" for t, _ in line):
        return _bezier(*xy, n)
    return _catmull_rom(xy, n)


def _seg_cross(a, b, c, d) -> bool:
    def orient(p, q, r):
        v = (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])
        return 0 if abs(v) < 1e-9 else (1 if v > 0 else -1)
    o1, o2, o3, o4 = orient(a, b, c), orient(a, b, d), orient(c, d, a), orient(c, d, b)
    if o1 != o2 and o3 != o4:
        return True

    def on(p, q, r):
        return min(p[0], r[0]) - 1e-9 <= q[0] <= max(p[0], r[0]) + 1e-9 and \
            min(p[1], r[1]) - 1e-9 <= q[1] <= max(p[1], r[1]) + 1e-9
    return (o1 == 0 and on(a, c, b)) or (o2 == 0 and on(a, d, b)) or \
        (o3 == 0 and on(c, a, d)) or (o4 == 0 and on(c, b, d))


def is_simple(lines: list[Line]) -> bool:
    """True if the closed outline does not cross or touch itself and has no degenerate edge."""
    for ln in lines:
        if math.dist(ln[0][1], ln[-1][1]) < MIN_EDGE:
            return False
    poly = []
    for ln in lines:
        poly.extend(sample(ln)[:-1])
    n = len(poly)
    segs = [(poly[i], poly[(i + 1) % n]) for i in range(n)]
    for i in range(n):
        for j in range(i + 2, n):
            if i == 0 and j == n - 1:
                continue                      # neighbours through the closing vertex
            if _seg_cross(*segs[i], *segs[j]):
                return False
    return True


def _similarity(a, b, a2, b2):
    """Map taking a->a2 and b->b2 (rotation, uniform scale, translation)."""
    v, w = (b[0] - a[0], b[1] - a[1]), (b2[0] - a2[0], b2[1] - a2[1])
    vv = v[0] ** 2 + v[1] ** 2
    if vv < 1e-12:
        return lambda p: (p[0] + a2[0] - a[0], p[1] + a2[1] - a[1])
    c = (v[0] * w[0] + v[1] * w[1]) / vv
    s = (v[0] * w[1] - v[1] * w[0]) / vv

    def f(p):
        x, y = p[0] - a[0], p[1] - a[1]
        return (a2[0] + c * x - s * y, a2[1] + s * x + c * y)
    return f


def move_corner(lines: list[Line], i: int, xy: Point) -> list[Line]:
    """Predict the outline after MovePatternPoint(i, xy): corner i starts line i and ends line i-1."""
    out = [list(ln) for ln in lines]
    n = len(out)
    for li, at_start in ((i % n, True), ((i - 1) % n, False)):
        ln = out[li]
        a, b = ln[0][1], ln[-1][1]
        a2, b2 = (xy, b) if at_start else (a, xy)
        f = _similarity(a, b, a2, b2)
        out[li] = [(ln[0][0], a2)] + [(t, f(p)) for t, p in ln[1:-1]] + [(ln[-1][0], b2)]
    return out


# ------------------------------------------------------------------ JSON reading
def piece_lines(piece) -> list[Line]:
    return [[(q["PointType"], (q["Position"]["x"], q["Position"]["y"])) for q in l["PointList"]]
            for l in piece["ShapeInfo"]["LineList"]]


def _is_outline_copy(piece, shape) -> bool:
    if not shape.get("IsClosed"):
        return False
    outline = {(round(q["Position"]["x"]), round(q["Position"]["y"]))
               for l in piece["ShapeInfo"]["LineList"] for q in l["PointList"]}
    starts = {(round(l["PointList"][0]["Position"]["x"]), round(l["PointList"][0]["Position"]["y"]))
              for l in shape.get("LineList", [])}
    return bool(starts) and len(starts & outline) / len(starts) > 0.5


def internal_signature(piece) -> list:
    """Real internal shapes (not CLO's outline copies) as sorted rounded point lists."""
    sig = []
    for s in piece.get("InternalLineList", []):
        if _is_outline_copy(piece, s):
            continue
        sig.append(tuple(sorted((round(q["Position"]["x"]), round(q["Position"]["y"]))
                                for l in s.get("LineList", []) for q in l["PointList"])))
    return sorted(sig)


def seam_topology(data) -> list:
    """Each seam pair as (piece, line index) for both sides, so rerouted seams show up."""
    where = {}
    for p in data.get("PatternList", []):
        for k, l in enumerate(p["ShapeInfo"]["LineList"]):
            where[l["ID"]] = (p["Name"], "edge", k)
        for s in p.get("InternalLineList", []):
            for k, l in enumerate(s.get("LineList", [])):
                where[l["ID"]] = (p["Name"], "internal", k)
    out = []
    for g in data.get("SeamLinePairGroupList", []):
        for pr in g["PairList"]:
            out.append(tuple(sorted((where.get(pr[s]["LineID"], ("?",)) for s in ("First", "Second")), key=str)))
    return sorted(out, key=str)


# ------------------------------------------------------------------ planning
def order_moves(lines: list[Line], moves: dict[int, Point], depth: int = 0) -> list[tuple[int, Point]] | None:
    """Sequence of (corner, xy) that reaches every target with a simple outline after each step.
    Greedy; when stuck, moves every remaining corner halfway first (up to 6 halvings)."""
    state, pending, steps, halvings = lines, dict(moves), [], 0
    while pending:
        for i in list(pending):
            cand = move_corner(state, i, pending[i])
            if is_simple(cand):
                state = cand
                steps.append((i, pending.pop(i)))
                break
        else:
            halvings += 1
            if depth >= 6 or halvings > 6:
                return None
            n = len(state)
            half = {i: ((state[i][0][1][0] + xy[0]) / 2, (state[i][0][1][1] + xy[1]) / 2) for i, xy in pending.items()}
            first = order_moves(state, half, depth + 1)
            if first is None:
                return None
            for i, xy in first:
                state = move_corner(state, i, xy)
            steps.extend(first)
            assert len(state) == n
    return steps


def plan_piece(live, target, tol=TOL, curve_tol=CURVE_TOL) -> dict:
    """Plan for one piece: {"steps": [(i, (x, y))], "unsupported": [reasons]}."""
    name = target["Name"]
    L, T = piece_lines(live), piece_lines(target)
    problems = []
    if len(L) != len(T):
        return {"steps": [], "unsupported": [f"{name}: {len(L)} edges in CLO, {len(T)} in the JSON (rebuild the piece)"]}
    for k, (a, b) in enumerate(zip(L, T)):
        if len(a) != len(b):
            problems.append(f"{name}: edge {k} has {len(a) - 2} curve points in CLO, {len(b) - 2} in the JSON")
    if problems:
        return {"steps": [], "unsupported": problems + [f"{name}: rebuild the piece to change its curve structure"]}
    moves = {i: T[i][0][1] for i in range(len(T)) if math.dist(L[i][0][1], T[i][0][1]) > tol}
    predicted = L
    for i, xy in moves.items():
        predicted = move_corner(predicted, i, xy)
    for k, (p, t) in enumerate(zip(predicted, T)):
        worst = max((math.dist(a[1], b[1]) for a, b in zip(p[1:-1], t[1:-1])), default=0.0)
        if worst > curve_tol:
            problems.append(f"{name}: edge {k} curve differs from what corner moves give by {worst:.1f} mm "
                            "(curve points cannot be moved alone; rebuild the piece)")
    if internal_signature(live) != internal_signature(target):
        problems.append(f"{name}: internal lines differ (not applied in place yet)")
    steps = []
    if moves:
        if not is_simple(T):
            problems.append(f"{name}: the target outline crosses itself; refusing (it would hang CLO)")
        else:
            steps = order_moves(L, moves)
            if steps is None:
                problems.append(f"{name}: no safe order of moves found (each tried step crossed the outline)")
                steps = []
    return {"steps": steps, "unsupported": problems}


def plan(live_data, target_data, tol=TOL, curve_tol=CURVE_TOL) -> dict:
    live = {p["Name"]: p for p in live_data.get("PatternList", [])}
    target = {p["Name"]: p for p in target_data.get("PatternList", [])}
    out = {"pieces": {}, "unsupported": []}
    for which, data in (("CLO", live_data), ("JSON", target_data)):
        names = [p["Name"] for p in data.get("PatternList", [])]
        dup = sorted({n for n in names if names.count(n) > 1})
        if dup:
            out["unsupported"].append(f"duplicate piece names in {which}: {dup} (pieces are matched by name)")
    for n in sorted(set(target) - set(live)):
        out["unsupported"].append(f"{n}: new piece in the JSON (not created in place yet)")
    for n in sorted(set(live) - set(target)):
        out["unsupported"].append(f"{n}: piece in CLO is missing from the JSON (not deleted in place)")
    if seam_topology(live_data) != seam_topology(target_data):
        out["unsupported"].append("seams are sewn between different edges than in CLO (not re-sewn in place yet)")
    for n in sorted(set(live) & set(target)):
        pp = plan_piece(live[n], target[n], tol, curve_tol)
        if pp["steps"]:
            out["pieces"][n] = pp["steps"]
        out["unsupported"].extend(pp["unsupported"])
    return out


# ------------------------------------------------------------------ running against CLO
def verify(after_data, target_data, tol=1.0, curve_tol=CURVE_TOL) -> list[str]:
    """Differences between the garment after applying and the target, outline points only."""
    after = {p["Name"]: p for p in after_data.get("PatternList", [])}
    bad = []
    for t in target_data.get("PatternList", []):
        a = after.get(t["Name"])
        if a is None:
            continue
        for k, (la, lt) in enumerate(zip(piece_lines(a), piece_lines(t))):
            if math.dist(la[0][1], lt[0][1]) > tol:
                bad.append(f"{t['Name']}: corner {k} at {tuple(round(v, 1) for v in la[0][1])}, "
                           f"wanted {tuple(round(v, 1) for v in lt[0][1])}")
            if len(la) == len(lt):
                worst = max((math.dist(p[1], q[1]) for p, q in zip(la[1:-1], lt[1:-1])), default=0.0)
                if worst > curve_tol:
                    bad.append(f"{t['Name']}: edge {k} curve off by {worst:.1f} mm")
    return bad


def run(send, json_path: str, work_dir: str, dry_run: bool = False, allow_partial: bool = False,
        tol: float = TOL) -> dict:
    """send(command, params) talks to the CLO plug-in. Returns a report dict with a status of
    "ok", "nothing_to_do", "dry_run", "unsupported" (nothing changed), "partial" or "mismatch"."""
    def api(f, *a):
        return send("call_api", {"module": "pattern_api", "function": f, "args": list(a)})["result"]

    os.makedirs(work_dir, exist_ok=True)
    target = json.load(open(json_path))
    before_path = os.path.join(work_dir, "apply_live_before.json")
    if os.path.exists(before_path):
        os.remove(before_path)
    api("ExportPatternJSON", before_path)
    live = json.load(open(before_path))
    p = plan(live, target, tol)
    report = {"json": json_path, "planned_moves": {n: len(s) for n, s in p["pieces"].items()},
              "unsupported": p["unsupported"], "live_before": before_path}
    if dry_run:
        report["steps"] = {n: [(i, [round(v, 2) for v in xy]) for i, xy in s] for n, s in p["pieces"].items()}
        report["status"] = "dry_run"
        return report
    if p["unsupported"] and not allow_partial:
        report["status"] = "unsupported"
        report["message"] = ("Nothing was changed. These differences cannot be applied in place; use "
                             "reimport_pattern, or pass allow_partial=True to apply only the corner moves.")
        return report
    if not p["pieces"]:
        report["status"] = "nothing_to_do"
        return report

    index = {}
    for i, n in enumerate(q["name"] for q in send("get_pattern_list", {})["patterns"]):
        index.setdefault(n, i)
    seams_before = len(live.get("SeamLinePairGroupList", []))
    done = {}
    for name, steps in p["pieces"].items():
        for i, xy in steps:
            api("MovePatternPoint", index[name], i, float(xy[0]), float(xy[1]))
        done[name] = len(steps)
    report["moved"] = done

    after_path = os.path.join(work_dir, "apply_live_after.json")
    if os.path.exists(after_path):
        os.remove(after_path)
    api("ExportPatternJSON", after_path)
    after = json.load(open(after_path))
    report["live_after"] = after_path
    report["verify"] = verify(after, target)
    seams_after = len(after.get("SeamLinePairGroupList", []))
    if seams_after != seams_before:
        report["verify"].append(f"seam groups changed: {seams_before} -> {seams_after}")
    if report["verify"]:
        report["status"] = "mismatch"
    else:
        report["status"] = "partial" if p["unsupported"] else "ok"
    return report
