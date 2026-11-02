"""Apply an edited pattern JSON to the live garment in place, without ImportPatternJSON.

ImportPatternJSON replaces the whole garment and drops what the JSON cannot hold (fabrics,
arrangement, elastic, graphics...). Most fit and grading edits only move corner points, and
CLO's MovePatternPoint does that in place: seams stay attached and follow their edges.
This module compares a target JSON with the live export, plans those moves, and runs them.

Verified CLO behaviour (2026.1, see docs/CAPABILITIES.md in the projects folder):
- MovePatternPoint(piece, i, x, y) takes absolute mm; i counts corner points only, in export order.
- Curve points of an edge follow its corners, keeping the curve's shape (modelled here as the
  similarity transform that maps the edge's old endpoints to its new ones).
- Every intermediate outline is checked for self-crossing before its move is sent, so no step
  leaves a twisted piece behind (CLO itself accepts such shapes silently; they are refused here
  because they are never a valid pattern).

What it does not do (reported as "unsupported", nothing is changed unless allow_partial):
pieces added or removed, a changed number of edges or curve points, curve shapes that corner
moves cannot produce, changed internal lines, seams sewn between different edges.
"""

from __future__ import annotations

import json
import math
import os

from . import graphics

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




def _rebuildable(target) -> list[str]:
    """Reasons a piece cannot be rebuilt from its JSON (empty list: it can)."""
    T = piece_lines(target)
    if not is_simple(T):
        return [f"{target['Name']}: the target outline crosses itself; refusing"]
    out = []
    for k, ln in enumerate(T):
        types = [t for t, _ in ln[1:-1]]
        if any(t not in ("Polyline", "Bezier Curve") for t in types):
            out.append(f"{target['Name']}: edge {k} has point types {types} that cannot be recreated")
        if "Bezier Curve" in types and (len(types) != 2 or set(types) != {"Bezier Curve"}):
            out.append(f"{target['Name']}: edge {k} mixes Bezier and other curve points")
    return out


def plan_piece(live, target, tol=TOL, curve_tol=CURVE_TOL) -> dict:
    """{"kind": "same" | "moves" | "rebuild", "steps": [(i, (x, y))], "why": [...], "unsupported": [...]}.
    "rebuild" means corner moves cannot reach the target; the piece must be recreated."""
    name = target["Name"]
    L, T = piece_lines(live), piece_lines(target)
    why = []
    if len(L) != len(T):
        why.append(f"{name}: {len(L)} edges in CLO, {len(T)} in the JSON")
    else:
        for k, (a, b) in enumerate(zip(L, T)):
            if len(a) != len(b) or [t for t, _ in a[1:-1]] != [t for t, _ in b[1:-1]]:
                why.append(f"{name}: edge {k} curve points differ in number or type")
    moves = {}
    if not why:
        moves = {i: T[i][0][1] for i in range(len(T)) if math.dist(L[i][0][1], T[i][0][1]) > tol}
        predicted = L
        for i, xy in moves.items():
            predicted = move_corner(predicted, i, xy)
        for k, (p, t) in enumerate(zip(predicted, T)):
            worst = max((math.dist(a[1], b[1]) for a, b in zip(p[1:-1], t[1:-1])), default=0.0)
            if worst > curve_tol:
                why.append(f"{name}: edge {k} curve differs from what corner moves give by {worst:.1f} mm")
    if internal_signature(live) != internal_signature(target):
        why.append(f"{name}: internal lines differ")
    if why:
        return {"kind": "rebuild", "steps": [], "why": why, "unsupported": _rebuildable(target)}
    if not moves:
        return {"kind": "same", "steps": [], "why": [], "unsupported": []}
    if not is_simple(T):
        return {"kind": "moves", "steps": [], "why": [],
                "unsupported": [f"{name}: the target outline crosses itself; refusing"]}
    steps = order_moves(L, moves)
    if steps is None:
        return {"kind": "rebuild", "steps": [], "why": [f"{name}: no safe order of corner moves"],
                "unsupported": _rebuildable(target)}
    return {"kind": "moves", "steps": steps, "why": [], "unsupported": []}


def _line_index(data):
    """LineID -> (piece name, "edge" | "internal", index)."""
    where = {}
    for p in data.get("PatternList", []):
        for k, l in enumerate(p["ShapeInfo"]["LineList"]):
            where[l["ID"]] = (p["Name"], "edge", k)
        for s in p.get("InternalLineList", []):
            for k, l in enumerate(s.get("LineList", [])):
                where[l["ID"]] = (p["Name"], "internal", k)
    return where


def seams_touching(data, names) -> list:
    """Seam pairs with at least one side on a piece in `names`, as
    [{"group": name, "fold": FoldData, "sides": [(piece, kind, line, side dict), (…)]}]."""
    where = _line_index(data)
    out = []
    for g in data.get("SeamLinePairGroupList", []):
        for pr in g["PairList"]:
            sides = [where.get(pr[s]["LineID"], ("?", "?", -1)) + (pr[s],) for s in ("First", "Second")]
            if any(sd[0] in names for sd in sides):
                out.append({"group": g.get("Name"), "fold": g.get("FoldData"), "sides": sides})
    return out


SPAN_TOL_MM = 3.0      # seam ends may sit this far past their edge's ends: spline lengths sampled
                       # here differ slightly from CLO's own (0.0001 of the perimeter seen on CLO exports)


def local_span(piece, line_idx, side, eps=None):
    """A seam side's LengthParam (fractions of the whole perimeter) as (lo, hi, forward)
    along its own line, or None if it runs off the line (by more than SPAN_TOL_MM)."""
    lens = [_polylen(sample(ln)) for ln in piece_lines(piece)]
    per = sum(lens) or 1.0
    if eps is None:
        eps = SPAN_TOL_MM / per
    s0 = sum(lens[:line_idx]) / per
    s1 = s0 + lens[line_idx] / per
    vals = []
    for v in (side["LengthParam"]["fStart"], side["LengthParam"]["fEnd"]):
        if v < s0 - eps and abs(v) < eps and abs(s1 - 1.0) < eps:
            v = 1.0                                   # 0 and 1 are the same point on the perimeter
        if v > s1 + eps and abs(v - 1.0) < eps and abs(s0) < eps:
            v = 0.0
        if not (s0 - eps <= v <= s1 + eps):
            return None
        vals.append(min(1.0, max(0.0, (v - s0) / max(s1 - s0, 1e-12))))
    a, b = vals
    return (min(a, b), max(a, b), b >= a)


def _polylen(pts):
    return sum(math.dist(pts[i], pts[i + 1]) for i in range(len(pts) - 1))


def linked_pairs(data) -> list[tuple[str, str]]:
    """Symmetric (mirror-linked) piece pairs from SymmetricDataList, as sorted name pairs."""
    names = {p["ID"]: p["Name"] for p in data.get("PatternList", [])}
    pairs = set()
    for e in data.get("SymmetricDataList", []):
        a, b = names.get(e.get("OriginPatternID")), names.get(e.get("SymmetricPatternID"))
        if a and b and a != b:
            pairs.add(tuple(sorted((a, b))))
    return sorted(pairs)


def mirror_axis(a, b, tol=0.5):
    """x of the vertical axis that mirrors piece a onto piece b edge for edge (edge i of b is the
    mirror of edge i of a, same point order and types, as SymmetryPatternPiece makes it), or None."""
    la, lb = piece_lines(a), piece_lines(b)
    if not la or len(la) != len(lb):
        return None
    c = (la[0][0][1][0] + lb[0][0][1][0]) / 2
    for ea, eb in zip(la, lb):
        if len(ea) != len(eb):
            return None
        for (ta, (xa, ya)), (tb, (xb, yb)) in zip(ea, eb):
            if ta != tb or abs(xb - (2 * c - xa)) > tol or abs(yb - ya) > tol:
                return None
    return c


def mirror_rebuilds(live_data, target_data, rebuild) -> dict:
    """{partner: leader} for mirror-linked pairs touched by a rebuild that can be rebuilt as a linked
    pair: the leader from the JSON, the partner as CLO's linked mirror copy of it. The leader is the
    side that needs rebuilding (the first by name when both do). When both need it, the partner's JSON
    outline must be the mirror of the leader's; otherwise they are rebuilt separately, unlinked."""
    target = {p["Name"]: p for p in target_data.get("PatternList", [])}
    out = {}
    for a, b in linked_pairs(live_data):
        ra, rb = a in rebuild, b in rebuild
        if not (ra or rb) or a not in target or b not in target:
            continue
        lead, part = (a, b) if ra else (b, a)
        if ra and rb and mirror_axis(target[lead], target[part]) is None:
            continue
        out[part] = lead
    return out


def plan(live_data, target_data, tol=TOL, curve_tol=CURVE_TOL) -> dict:
    """{"pieces": {name: steps}, "rebuild": {name: [why]}, "unsupported": [...],
    "follows": {partner: leader}, "mirror_only": [partners whose JSON target is ignored]}.
    In a mirror-linked pair CLO repeats every move on the partner, so only one side is moved."""
    live = {p["Name"]: p for p in live_data.get("PatternList", [])}
    target = {p["Name"]: p for p in target_data.get("PatternList", [])}
    out = {"pieces": {}, "rebuild": {}, "unsupported": [], "follows": {}, "mirror_only": [], "notes": []}
    for which, data in (("CLO", live_data), ("JSON", target_data)):
        names = [p["Name"] for p in data.get("PatternList", [])]
        dup = sorted({n for n in names if names.count(n) > 1})
        if dup:
            out["unsupported"].append(f"duplicate piece names in {which}: {dup} (pieces are matched by name)")
    for n in sorted(set(target) - set(live)):
        out["unsupported"].append(f"{n}: new piece in the JSON (not created in place yet)")
    for n in sorted(set(live) - set(target)):
        out["unsupported"].append(f"{n}: piece in CLO is missing from the JSON (not deleted in place)")
    for n in sorted(set(live) & set(target)):
        pp = plan_piece(live[n], target[n], tol, curve_tol)
        if pp["kind"] == "moves" and pp["steps"]:
            out["pieces"][n] = pp["steps"]
        elif pp["kind"] == "rebuild":
            out["rebuild"][n] = pp["why"]
        out["unsupported"].extend(pp["unsupported"])
    out["mirror_rebuild"] = mirror_rebuilds(live_data, target_data, out["rebuild"])
    for a, b in linked_pairs(live_data):
        if a in out["rebuild"] or b in out["rebuild"]:
            part = a if a in out["mirror_rebuild"] else b if b in out["mirror_rebuild"] else None
            if part is None:
                out["notes"].append(f"{a}/{b} are mirror-linked but their JSON outlines are not mirror "
                                    f"images: rebuilt separately, the link is lost")
                continue
            lead = out["mirror_rebuild"][part]
            out["rebuild"].setdefault(part, [f"{part}: rebuilt as the linked mirror of {lead}"])
            if part in out["pieces"]:
                del out["pieces"][part]
            if lead in out["rebuild"] and mirror_axis(target[lead], target[part]) is None:
                out["mirror_only"].append(part)
                out["notes"].append(f"{part} is mirror-linked to {lead}: it is rebuilt as {lead}'s mirror; "
                                    f"its outline in the JSON is not applied")
            continue
        ma, mb = a in out["pieces"], b in out["pieces"]
        if ma and mb:
            out["follows"][b] = a
            del out["pieces"][b]
        elif ma or mb:
            lead, part = (a, b) if ma else (b, a)
            out["follows"][part] = lead
            out["mirror_only"].append(part)
            out["notes"].append(f"{part} is mirror-linked to {lead}: it will mirror {lead}'s change; "
                                f"its outline in the JSON is not applied")
    # Seams: those on rebuilt pieces are re-sewn from the JSON; every other seam must match already.
    rb = set(out["rebuild"])
    keep = lambda topo: [s for s in topo if not any(side[0] in rb for side in s)]
    if keep(seam_topology(live_data)) != keep(seam_topology(target_data)):
        out["unsupported"].append("seams are sewn between different edges than in CLO (only seams on rebuilt pieces are re-sewn)")
    for s in seams_touching(target_data, rb):
        for name, kind, li, side in s["sides"]:
            if kind != "edge":
                out["unsupported"].append(f"{name}: a seam on internal line {li} touches rebuilt piece(s); not re-sewn yet")
            elif name in target and local_span(target[name], li, side) is None:
                out["unsupported"].append(f"{name}: seam {s['group']} runs past the end of edge {li}; cannot re-sew")
    return out


def _point_at(piece, kind, idx, f):
    """Point at perimeter fraction f of a piece's outline (kind "edge") or of the internal
    shape that contains line idx (kind "internal"; returns None, not checked)."""
    if kind != "edge":
        return None
    dense = []
    for ln in piece_lines(piece):
        pts = sample(ln)
        dense.extend(pts if not dense else pts[1:])
    total = _polylen(dense) or 1.0
    want, acc = (f % 1.0) * total, 0.0
    for i in range(len(dense) - 1):
        seg = math.dist(dense[i], dense[i + 1])
        if acc + seg >= want:
            w = (want - acc) / seg if seg else 0.0
            return (dense[i][0] + w * (dense[i + 1][0] - dense[i][0]), dense[i][1] + w * (dense[i + 1][1] - dense[i][1]))
        acc += seg
    return dense[-1]


def stale_seams(data) -> list:
    """Seams whose LengthParam no longer fits the edge it names (perimeter changed, positions
    not recalculated). Returned as the same keys seam_direction_errors uses."""
    pieces = {p["Name"]: p for p in data.get("PatternList", [])}
    out = []
    for s in seams_touching(data, set(pieces)):
        if any(k == "edge" and local_span(pieces[n], i, sd) is None for n, k, i, sd in s["sides"]):
            out.append(tuple(sorted((n, k, i) for n, k, i, _ in s["sides"])))
    return out


def seam_direction_errors(after_data, target_data, tol=0.03) -> list[str]:
    """Seams whose sides sit on different parts of their edges, or run against each other
    differently, than in the JSON (a reversed side twists the garment). Compared per edge as
    (start, end) fractions of the edge with a tolerance, so small drift in the JSON's seam positions
    after an edge changed length is tolerated; seams whose positions don't fit their edge at all
    are skipped (see stale_seams)."""
    def table(data):
        pieces = {p["Name"]: p for p in data.get("PatternList", [])}
        out = {}
        for s in seams_touching(data, set(pieces)):
            sides = sorted(s["sides"], key=lambda sd: (sd[0], sd[1], sd[2]))
            key = tuple((n, k, i) for n, k, i, _ in sides)
            spans = [local_span(pieces[n], i, sd) if k == "edge" else None for n, k, i, sd in sides]
            out.setdefault(key, []).append(spans)
        return out

    def same(a, b):
        if None in a or None in b:
            return True                              # internal lines / stale: not compared
        close = all(abs(x[0] - y[0]) < tol and abs(x[1] - y[1]) < tol for x, y in zip(a, b))
        rel_a, rel_b = a[0][2] == a[1][2], b[0][2] == b[1][2]   # do the two sides run the same way?
        return close and rel_a == rel_b

    got_t, want_t = table(after_data), table(target_data)
    bad = []
    for key, wants in want_t.items():
        for w in wants:
            if None in w:
                continue
            if not any(same(g, w) for g in got_t.get(key, [])):
                bad.append(f"seam {key}: sewn in a different direction or position than in the JSON")
    return bad

# ------------------------------------------------------------------ running against CLO
def verify(after_data, target_data, tol=1.0, curve_tol=CURVE_TOL, skip=()) -> list[str]:
    """Differences between the garment after applying and the target: outlines and seam layout.
    Pieces in `skip` (mirror-linked partners that follow another piece) are not compared."""
    after = {p["Name"]: p for p in after_data.get("PatternList", [])}
    bad = []
    for t in target_data.get("PatternList", []):
        if t["Name"] in skip:
            continue
        a = after.get(t["Name"])
        if a is None:
            bad.append(f"{t['Name']}: missing after applying")
            continue
        la_all, lt_all = piece_lines(a), piece_lines(t)
        if len(la_all) != len(lt_all):
            bad.append(f"{t['Name']}: {len(la_all)} edges, wanted {len(lt_all)}")
            continue
        for k, (la, lt) in enumerate(zip(la_all, lt_all)):
            if math.dist(la[0][1], lt[0][1]) > tol:
                bad.append(f"{t['Name']}: corner {k} at {tuple(round(v, 1) for v in la[0][1])}, "
                           f"wanted {tuple(round(v, 1) for v in lt[0][1])}")
            if len(la) == len(lt):
                worst = max((math.dist(p[1], q[1]) for p, q in zip(la[1:-1], lt[1:-1])), default=0.0)
                if worst > curve_tol:
                    bad.append(f"{t['Name']}: edge {k} curve off by {worst:.1f} mm")
            else:
                bad.append(f"{t['Name']}: edge {k} has {len(la) - 2} curve points, wanted {len(lt) - 2}")
    if sorted(map(str, seam_topology(after_data))) != sorted(map(str, seam_topology(target_data))):
        bad.append("seam layout differs from the JSON (which edges are sewn to which)")
    bad.extend(seam_direction_errors(after_data, target_data))
    return bad


def _capture(api, send, idx) -> dict:
    """Per-piece settings that a rebuild must carry over (all readable through the API)."""
    cap = {}
    for key, fn, mod in (("fabric", "GetFabricIndexForPattern", "fabric_api"),
                         ("arrangement", "GetArrangementOfPattern", "pattern_api"),
                         ("layer", "GetPatternLayer", "pattern_api"),
                         ("shrinkage", "GetShrinkagePercentage", "pattern_api"),
                         ("grain", "GetPatternPieceGrainDirection", "pattern_api"),
                         ("particle", "GetParticleDistanceOfPattern", "pattern_api")):
        try:
            cap[key] = api(fn, idx, module=mod)
        except Exception as e:                      # keep going; report what was not carried
            cap[key] = None
            cap.setdefault("_errors", []).append(f"{key}: {e}")
    return cap


def _restore(api, send, idx, cap, elastic, lines_ids, warnings, name):
    def tryset(label, fn, *a, module="pattern_api"):
        try:
            api(fn, *a, module=module)
        except Exception as e:
            warnings.append(f"{name}: could not restore {label}: {e}")
    if isinstance(cap.get("fabric"), int) and cap["fabric"] >= 0:
        tryset("fabric", "AssignFabricToPattern", cap["fabric"], idx, 3, module="fabric_api")
    arr = cap.get("arrangement") or {}
    if arr.get("ArrangementName"):
        try:
            rows = api("GetArrangementList")
            rows = json.loads(rows) if isinstance(rows, str) else rows
            points = {r["ArrangementName"]: int(r["ArrangementIndex"]) for r in rows}
        except Exception:
            points = {}
        if arr["ArrangementName"] in points:
            tryset("arrangement", "SetArrangement", idx, points[arr["ArrangementName"]])
            tryset("arrangement offsets", "SetArrangementPosition", idx, round(float(arr["ArrangementOffsetX"])),
                   round(float(arr["ArrangementOffsetY"])), round(float(arr["ArrangementOffsetZ"])))
            tryset("orientation", "SetArrangementOrientation", idx, round(float(arr["ArrangementOrientation"])))
            if arr.get("ArrangementType"):
                tryset("arrangement style", "SetArrangementShapeStyle", idx, arr["ArrangementType"])
        else:
            warnings.append(f"{name}: arrangement point {arr['ArrangementName']!r} unavailable (no avatar?)")
    if cap.get("layer"):
        tryset("layer", "SetPatternLayer", idx, int(cap["layer"]))
    shr = cap.get("shrinkage") or {}
    if shr and (float(shr.get("Width", 100)) != 100 or float(shr.get("Height", 100)) != 100):
        tryset("shrinkage", "SetWidthShrinkagePercentage", idx, float(shr["Width"]))
        tryset("shrinkage", "SetHeightShrinkagePercentage", idx, float(shr["Height"]))
    if cap.get("grain"):
        tryset("grain", "SetPatternPieceGrainDirection", idx, float(cap["grain"]))
    if cap.get("particle"):
        tryset("particle distance", "SetParticleDistanceOfPattern", idx, float(cap["particle"]))
    for e in elastic:
        li = lines_ids.index(e["line_id"]) if "line_id" in e and e["line_id"] in lines_ids else e.get("line")
        if li is None:
            warnings.append(f"{name}: elastic line {e.get('line_id')} not found")
            continue
        tryset("elastic", "SetPatternPieceElastic", idx, int(li), True)
        tryset("elastic length", "SetPatternPieceElasticTotalLength", idx, int(li), float(e["length"]))
        if e.get("strength") is not None:
            tryset("elastic strength", "SetPatternPieceElasticStrength", idx, int(li), float(e["strength"]))


def _create_points(target) -> list:
    """Outline as CreatePatternWithPoints input: corners 0, spline points 2, Bezier controls 3."""
    code = {"Polyline": 2, "Bezier Curve": 3}
    pts = []
    for ln in piece_lines(target):
        pts.append([ln[0][1][0], ln[0][1][1], 0])
        pts.extend([p[0], p[1], code[t]] for t, p in ln[1:-1])
    return pts


def _internal_shapes(target) -> list:
    """Real internal shapes as (points for CreateInternalShapeWithPoints, closed)."""
    code = {"Polyline": 2, "Bezier Curve": 3}
    out = []
    for s in target.get("InternalLineList", []):
        if _is_outline_copy(target, s) or s.get("ShapeType") == 2:
            continue
        pts = []
        lines = s.get("LineList", [])
        for k, l in enumerate(lines):
            q = l["PointList"]
            pts.append([q[0]["Position"]["x"], q[0]["Position"]["y"], 0])
            pts.extend([p["Position"]["x"], p["Position"]["y"], code.get(p["PointType"], 2)] for p in q[1:-1])
            if k == len(lines) - 1 and not s.get("IsClosed"):
                pts.append([q[-1]["Position"]["x"], q[-1]["Position"]["y"], 0])
        out.append((pts, bool(s.get("IsClosed"))))
    return out


def run(send, json_path: str, work_dir: str, dry_run: bool = False, allow_partial: bool = False,
        tol: float = TOL, rebuild: bool = False, state_path: str | None = None) -> dict:
    """send(command, params) talks to the CLO plug-in. Returns a report whose status is "ok",
    "nothing_to_do", "dry_run", "unsupported" (nothing changed), "partial" or "mismatch".

    rebuild=True recreates pieces that corner moves cannot reach (changed curves, edge counts or
    internal lines): new outline and internal lines from the JSON, its seams re-sewn from the JSON,
    settings carried over (fabric, arrangement, layer, shrinkage, grain, particle distance, and
    elastic from the state file), then the old piece deleted. Graphics on a rebuilt piece are put back
    at the same offset from its bounding-box centre and the same size (rotation is reported, not set).
    Fold angles of its internal lines are not carried over (reported). Simulate afterwards."""
    def api(f, *a, module="pattern_api"):
        return send("call_api", {"module": module, "function": f, "args": list(a)})["result"]

    def api_t(f, *a):
        return send("call_api", {"module": "pattern_api", "function": f, "args": list(a),
                                 "inner_lists_as_tuples": True})["result"]

    def export(path):
        if os.path.exists(path):
            os.remove(path)
        api("ExportPatternJSON", path)
        return json.load(open(path))

    os.makedirs(work_dir, exist_ok=True)
    target = json.load(open(json_path))
    if state_path is None:
        guess = os.path.splitext(json_path)[0] + ".state.json"
        state_path = guess if os.path.exists(guess) else None
    state = json.load(open(state_path)) if state_path else {}
    before_path = os.path.join(work_dir, "apply_live_before.json")
    live = export(before_path)
    p = plan(live, target, tol)
    report = {"json": json_path, "planned_moves": {n: len(s) for n, s in p["pieces"].items()},
              "mirrored_by_clo": p["follows"], "needs_rebuild": p["rebuild"],
              "unsupported": list(p["unsupported"]), "live_before": before_path,
              "warnings": list(p["notes"])}
    st = stale_seams(target)
    if st:
        report["warnings"].append(f"{len(st)} seam(s) in the JSON have positions that don't fit their edges "
                                  "(LengthParam not recalculated after an edge changed). CLO's seams follow "
                                  "their edges anyway, so this only matters for rebuilt pieces; their seam "
                                  "direction is not checked: " + ", ".join(str(k) for k in st[:4]))
    if p["rebuild"] and not rebuild:
        report["unsupported"].append("pieces need rebuilding (pass rebuild=True): " + ", ".join(sorted(p["rebuild"])))
    if dry_run:
        report["steps"] = {n: [(i, [round(v, 2) for v in xy]) for i, xy in s] for n, s in p["pieces"].items()}
        report["status"] = "dry_run"
        return report
    if report["unsupported"] and not allow_partial:
        report["status"] = "unsupported"
        report["message"] = ("Nothing was changed. Fix or accept the differences listed under unsupported, "
                             "use reimport_pattern, or pass allow_partial=True to apply what is supported.")
        return report
    todo_rebuild = sorted(p["rebuild"]) if rebuild else []
    if not p["pieces"] and not todo_rebuild:
        report["status"] = "nothing_to_do"
        return report

    def index_of():
        idx = {}
        for i, n in enumerate(q["name"] for q in send("get_pattern_list", {})["patterns"]):
            idx.setdefault(n, i)
        return idx

    # 1. corner moves
    index = index_of()
    done = {}
    for name, steps in p["pieces"].items():
        for i, xy in steps:
            api("MovePatternPoint", index[name], i, float(xy[0]), float(xy[1]))
        done[name] = len(steps)
    report["moved"] = done

    # 2. rebuilds: create every new piece first, so seams between two rebuilt pieces can be sewn
    tmap = {t["Name"]: t for t in target["PatternList"]}
    lmap = {q["Name"]: q for q in live["PatternList"]}
    partners = {k: v for k, v in p["mirror_rebuild"].items() if k in todo_rebuild} if rebuild else {}
    # leaders first: a partner is made from its rebuilt leader
    todo_rebuild = [n for n in todo_rebuild if n not in partners] + [n for n in todo_rebuild if n in partners]
    new_idx, captured, order = {}, {}, []
    gapi = lambda f, *a: api(f, *a, module="utility_api")
    graphics_before, gwarn = (graphics.capture(gapi, [q["name"] for q in send("get_pattern_list", {})["patterns"]],
                                               only=set(todo_rebuild),
                                               bbox_of=lambda n: graphics.bbox_from_piece(lmap[n], sample))
                                if todo_rebuild else ([], []))
    report["warnings"].extend(gwarn)
    for name in todo_rebuild:
        index = index_of()
        captured[name] = _capture(api, send, index[name])
        if captured[name].get("_errors"):
            report["warnings"].extend(f"{name}: could not read {e}" for e in captured[name]["_errors"])
        if name in partners:
            lead = partners[name]
            if lead not in new_idx:
                report["warnings"].append(f"{name}: its leader {lead} was not rebuilt; {name} left as it was")
                continue
            try:
                n_before = api("GetPatternCount")
                api("SymmetryPatternPiece", new_idx[lead], True)
                new_idx[name] = n_before
                order.append(name)
                # place it where the JSON has it, or where it was if it only mirrors its leader
                want = (tmap if name not in p["mirror_only"] else lmap)[name]
                want0 = piece_lines(want)[0][0][1]
                # CLO mirrors the copy about an axis of its own choosing: read its corner 0 back
                # (exported pieces are in index order) and move the whole piece into place
                pieces_now = export(os.path.join(work_dir, "apply_mirror_probe.json"))["PatternList"]
                copy = pieces_now[new_idx[name]]
                if len(piece_lines(copy)) != len(piece_lines(tmap[lead])):
                    raise RuntimeError("the mirror copy has a different edge count than its leader")
                c0 = piece_lines(copy)[0][0][1]
                api("SetPatternPieceMove", new_idx[name], float(want0[0] - c0[0]), float(want0[1] - c0[1]))
            except Exception as e:
                report["warnings"].append(f"{name}: making the linked mirror of {lead} failed: {e}")
                new_idx.pop(name, None)
                if name in order:
                    order.remove(name)
            continue
        try:
            n_before = api("GetPatternCount")
            api_t("CreatePatternWithPoints", _create_points(tmap[name]))
            new_idx[name] = n_before                   # new pieces are appended
            order.append(name)
            for pts, closed in _internal_shapes(tmap[name]):
                api_t("CreateInternalShapeWithPoints", new_idx[name], pts, closed)
            for s in tmap[name].get("InternalLineList", []):
                f = (s.get("FoldData") or {}).get("iAngle")
                if f not in (None, 180) and not _is_outline_copy(tmap[name], s):
                    report["warnings"].append(f"{name}: internal line fold angle {f} not set (no API)")
        except Exception as e:
            report["warnings"].append(f"{name}: creating the new piece failed: {e}")
            new_idx.pop(name, None)
            if name in order:
                order.remove(name)
    # 3. sew the rebuilt pieces' seams from the JSON (the old piece still exists, so indices hold)
    index = index_of()
    sewn, failed = 0, []
    for s in seams_touching(target, set(new_idx)):
        args = []
        for name, kind, li, side in s["sides"]:
            span = local_span(tmap[name], li, side)
            pidx = new_idx.get(name, index.get(name))
            args.append((pidx, li, span))
        if any(a[2] is None or a[0] is None for a in args):
            failed.append(s["group"])
            continue
        (pa, la, (a0, a1, da)), (pb, lb, (b0, b1, db)) = args
        try:
            api("AddSeamlinePairGroupPartial", pa, la, float(a0), float(a1), bool(da),
                pb, lb, float(b0), float(b1), bool(db))
            sewn += 1
        except Exception as e:
            failed.append(f"{s['group']}: {e}")
    report["resewn"] = sewn
    if failed:
        report["warnings"].append(f"seams not re-sewn: {failed}")

    # 4. delete the old pieces (highest index first), rename and restore the new ones
    index = index_of()
    for name in sorted(new_idx, key=lambda n: -index[n]):
        api("DeletePatternPiece", index[name])
    names_now = [q["name"] for q in send("get_pattern_list", {})["patterns"]]
    # the new pieces are the last len(new_idx) pieces, in creation order
    created = [n for n in order if n in new_idx]
    first_new = len(names_now) - len(created)
    for k, name in enumerate(created):
        idx = first_new + k
        api("SetPatternPieceName", idx, name)
        ids = [l["ID"] for l in tmap[name]["ShapeInfo"]["LineList"]]
        elastic = state.get("pieces", {}).get(name, {}).get("elastic", [])
        _restore(api, send, idx, captured[name], elastic, ids, report["warnings"], name)
    report["rebuilt"] = created
    if graphics_before:
        index = index_of()
        done, gwarn = graphics.restore(gapi, [g for g in graphics_before if g["piece"] in created], index,
                                       lambda n: graphics.bbox_from_piece(tmap[n], sample))
        report["graphics_restored"] = done
        report["warnings"].extend(gwarn)
    if created:
        report["warnings"].append("Rebuilt pieces start from their arrangement point: simulate to drape them.")

    # 5. verify
    after = export(os.path.join(work_dir, "apply_live_after.json"))
    report["live_after"] = os.path.join(work_dir, "apply_live_after.json")
    report["verify"] = verify(after, target, skip=set(p["mirror_only"]))
    if report["verify"]:
        report["status"] = "mismatch"
    else:
        report["status"] = "partial" if (report["unsupported"] or failed) else "ok"
    return report
