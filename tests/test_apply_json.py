"""apply_json: planning corner moves that never leave an outline crossing itself (no CLO needed)."""

import copy

from clo3d_mcp import apply_json as aj


def piece(name, corners, curve=None, pid="P"):
    """A pattern-JSON piece from corner points; curve={edge index: [interior points]} as Polyline."""
    curve = curve or {}
    lines = []
    n = len(corners)
    for k in range(n):
        a, b = corners[k], corners[(k + 1) % n]
        pts = [("Straight", a)] + [("Polyline", c) for c in curve.get(k, [])] + [("Straight", b)]
        lines.append({"ID": f"{pid}{k}", "PointList": [
            {"PointType": t, "Position": {"x": float(x), "y": float(y)}} for t, (x, y) in pts]})
    return {"Name": name, "ID": pid, "ShapeInfo": {"LineList": lines}, "InternalLineList": []}


def data(*pieces, seams=()):
    return {"PatternList": list(pieces), "SeamLinePairGroupList": list(seams)}


SQUARE = [(0, 0), (100, 0), (100, 100), (0, 100)]


def test_simple_and_crossing():
    assert aj.is_simple(aj.piece_lines(piece("A", SQUARE)))
    bow = [(0, 0), (100, 100), (100, 0), (0, 100)]
    assert not aj.is_simple(aj.piece_lines(piece("A", bow)))


def test_degenerate_edge_is_not_simple():
    assert not aj.is_simple(aj.piece_lines(piece("A", [(0, 0), (0.2, 0), (100, 100), (0, 100)])))


def test_no_change_plans_nothing():
    p = plan = aj.plan(data(piece("A", SQUARE)), data(piece("A", SQUARE)))
    assert p["pieces"] == {} and p["unsupported"] == []


def test_simple_move_planned():
    target = piece("A", [(0, 0), (100, 0), (100, 140), (0, 100)])
    p = aj.plan(data(piece("A", SQUARE)), data(target))
    assert p["pieces"] == {"A": [(2, (100.0, 140.0))]}
    assert p["unsupported"] == []


def test_order_avoids_intermediate_crossing():
    # Shift the square 300 mm right. Moving corner 0 first would cross edge 1-2.
    shifted = [(x + 300, y) for x, y in SQUARE]
    p = aj.plan(data(piece("A", SQUARE)), data(piece("A", shifted)))
    steps = p["pieces"]["A"]
    assert sorted(i for i, _ in steps if _ in shifted) == [0, 1, 2, 3]
    state = aj.piece_lines(piece("A", SQUARE))
    for i, xy in steps:
        state = aj.move_corner(state, i, xy)
        assert aj.is_simple(state), f"crossed after moving corner {i}"
    assert [ln[0][1] for ln in state] == [tuple(map(float, c)) for c in shifted]


def test_target_that_crosses_is_refused():
    p = aj.plan(data(piece("A", SQUARE)), data(piece("A", [(0, 0), (100, 0), (0, 100), (100, 100)])))
    assert "A" not in p["pieces"]
    assert any("crosses itself" in u for u in p["unsupported"])


def test_curve_follows_corner_move():
    # A curve on the bottom edge; moving its end corner scales the curve. Target built the same way.
    live = piece("A", SQUARE, curve={0: [(50, -20)]})
    lines = aj.move_corner(aj.piece_lines(live), 1, (120, 0))
    tgt = copy.deepcopy(live)
    for l, ln in zip(tgt["ShapeInfo"]["LineList"], lines):
        for q, (_, (x, y)) in zip(l["PointList"], ln):
            q["Position"] = {"x": x, "y": y}
    p = aj.plan(data(live), data(tgt))
    assert p["pieces"] == {"A": [(1, (120.0, 0.0))]} and p["unsupported"] == []


def test_curve_reshaped_alone_needs_rebuild():
    live = piece("A", SQUARE, curve={0: [(50, -20)]})
    tgt = piece("A", SQUARE, curve={0: [(50, -45)]})
    p = aj.plan(data(live), data(tgt))
    assert "A" in p["rebuild"] and any("curve differs" in w for w in p["rebuild"]["A"])
    assert p["unsupported"] == []


def test_structure_change_needs_rebuild():
    p = aj.plan(data(piece("A", SQUARE)), data(piece("A", SQUARE, curve={0: [(50, -20)]})))
    assert any("curve points" in w for w in p["rebuild"]["A"])
    p = aj.plan(data(piece("A", SQUARE)), data(piece("A", SQUARE + [(-20, 50)])))
    assert any("edges in CLO" in w for w in p["rebuild"]["A"])


def test_rebuild_of_crossing_target_is_refused():
    bow = [(0, 0), (100, 100), (100, 0), (0, 100), (-20, 50)]
    p = aj.plan(data(piece("A", SQUARE)), data(piece("A", bow)))
    assert any("crosses itself" in u for u in p["unsupported"])


def test_local_span_converts_perimeter_fractions():
    sq = piece("A", SQUARE)                      # perimeter 400, edge 1 spans 0.25..0.5
    side = {"LengthParam": {"fStart": 0.5, "fEnd": 0.25}}
    assert aj.local_span(sq, 1, side) == (0.0, 1.0, False)
    side = {"LengthParam": {"fStart": 0.3, "fEnd": 0.45}}
    lo, hi, fwd = aj.local_span(sq, 1, side)
    assert abs(lo - 0.2) < 1e-9 and abs(hi - 0.8) < 1e-9 and fwd
    last = {"LengthParam": {"fStart": 0.75, "fEnd": 0.0}}      # 0.0 means the end of the last edge
    assert aj.local_span(sq, 3, last) == (0.0, 1.0, True)
    assert aj.local_span(sq, 0, side) is None                  # runs off edge 0


def test_create_points_codes():
    p = piece("A", SQUARE, curve={0: [(50, -20)]})
    pts = aj._create_points(p)
    assert pts[0] == [0.0, 0.0, 0] and pts[1] == [50.0, -20.0, 2] and pts[2] == [100.0, 0.0, 0]
    assert len(pts) == 5


def test_seam_direction_errors_catch_reversed_sides():
    a, b = piece("A", SQUARE, pid="A"), piece("B", [(200, 0), (300, 0), (300, 100), (200, 100)], pid="B")

    def seam(a_start, a_end, b_start, b_end):
        return {"Name": "S", "PairList": [{
            "First": {"LineID": "A1", "LengthParam": {"fStart": a_start, "fEnd": a_end}},
            "Second": {"LineID": "B3", "LengthParam": {"fStart": b_start, "fEnd": b_end}}}]}
    # A's right edge bottom->top sewn to B's left edge bottom->top
    want = data(a, b, seams=[seam(0.25, 0.5, 1.0, 0.75)])
    same = data(a, b, seams=[seam(0.5, 0.25, 0.75, 1.0)])          # both sides flipped: same seam
    twisted = data(a, b, seams=[seam(0.25, 0.5, 0.75, 1.0)])       # one side flipped: twisted
    assert aj.seam_direction_errors(want, want) == []
    assert aj.seam_direction_errors(same, want) == []
    assert aj.seam_direction_errors(twisted, want) != []


def test_added_and_missing_pieces_reported():
    p = aj.plan(data(piece("A", SQUARE)), data(piece("B", SQUARE, pid="Q")))
    text = " ".join(p["unsupported"])
    assert "B: new piece" in text and "A: piece in CLO is missing" in text


def test_rerouted_seam_reported():
    a, b = piece("A", SQUARE, pid="A"), piece("B", [(200, 0), (300, 0), (300, 100), (200, 100)], pid="B")

    def seam(la, lb):
        side = lambda line: {"LineID": line, "LengthParam": {"fStart": 0, "fEnd": 1}}
        return {"PairList": [{"First": side(la), "Second": side(lb)}]}
    p = aj.plan(data(a, b, seams=[seam("A1", "B3")]), data(a, b, seams=[seam("A2", "B3")]))
    assert any("seams are sewn" in u for u in p["unsupported"])


def test_run_dry_and_unsupported(tmp_path):
    import json
    live = data(piece("A", SQUARE))
    target_path = tmp_path / "t.json"
    target_path.write_text(json.dumps(data(piece("A", [(0, 0), (100, 0), (100, 140), (0, 100)]))))
    calls = []

    def send(cmd, params):
        calls.append((cmd, params))
        if params.get("function") == "ExportPatternJSON":
            open(params["args"][0], "w").write(json.dumps(live))
            return {"result": True}
        if cmd == "get_pattern_list":
            return {"patterns": [{"index": 0, "name": "A"}]}
        if params.get("function") == "MovePatternPoint":
            i, x, y = params["args"][1:]
            pc = live["PatternList"][0]
            lines = aj.move_corner(aj.piece_lines(pc), i, (x, y))
            for l, ln in zip(pc["ShapeInfo"]["LineList"], lines):
                for q, (_, (px, py)) in zip(l["PointList"], ln):
                    q["Position"] = {"x": px, "y": py}
            return {"result": None}
        return {"result": None}

    r = aj.run(send, str(target_path), str(tmp_path / "w"), dry_run=True)
    assert r["status"] == "dry_run" and not any(p.get("function") == "MovePatternPoint" for _, p in calls)
    r = aj.run(send, str(target_path), str(tmp_path / "w"))
    assert r["status"] == "ok", r
    assert r["moved"] == {"A": 1} and r["verify"] == []


def test_stale_seam_positions_are_flagged_not_failed():
    a, b = piece("A", SQUARE, pid="A"), piece("B", [(200, 0), (300, 0), (300, 100), (200, 100)], pid="B")
    seam = {"Name": "S", "PairList": [{
        "First": {"LineID": "A1", "LengthParam": {"fStart": 0.25, "fEnd": 0.5}},
        "Second": {"LineID": "B3", "LengthParam": {"fStart": 1.0, "fEnd": 0.75}}}]}
    good = data(a, b, seams=[seam])
    tall = piece("A", [(0, 0), (300, 0), (300, 100), (0, 100)], pid="A")    # edge 0 longer: 0.25 now off edge 1
    stale = data(tall, b, seams=[seam])
    assert aj.stale_seams(good) == [] and len(aj.stale_seams(stale)) == 1
    assert aj.seam_direction_errors(good, stale) == []


def test_linked_pair_moves_one_side_only():
    right, left = piece("R", SQUARE, pid="R"), piece("L", [(-x, y) for x, y in SQUARE], pid="L")
    live = data(right, left)
    live["SymmetricDataList"] = [{"OriginPatternID": "R", "SymmetricPatternID": "L"},
                                 {"OriginPatternID": "L", "SymmetricPatternID": "R"}]
    both = data(piece("R", [(0, 0), (100, 0), (100, 140), (0, 100)], pid="R"),
                piece("L", [(0, 0), (-100, 0), (-100, 140), (0, 100)], pid="L"))
    p = aj.plan(live, both)
    assert list(p["pieces"]) == ["L"] and p["follows"] == {"R": "L"} and p["mirror_only"] == []
    one = data(piece("R", [(0, 0), (100, 0), (100, 140), (0, 100)], pid="R"), left)
    p = aj.plan(live, one)
    assert list(p["pieces"]) == ["R"] and p["mirror_only"] == ["L"]


def _linked(a, b):
    return [{"OriginPatternID": a, "SymmetricPatternID": b}, {"OriginPatternID": b, "SymmetricPatternID": a}]


def test_mirror_axis():
    r = piece("R", SQUARE, {1: [(110, 50)]}, pid="R")
    l = piece("L", [(300 - x, y) for x, y in SQUARE], {1: [(190, 50)]}, pid="L")
    assert aj.mirror_axis(r, l) == 150
    off = piece("L", [(300 - x, y) for x, y in SQUARE], {1: [(195, 50)]}, pid="L")
    assert aj.mirror_axis(r, off) is None


def test_rebuilt_pair_stays_linked():
    """Both sides' curves changed as mirror images: the first is rebuilt, the other is its mirror."""
    live = data(piece("R", SQUARE, {1: [(110, 50)]}, pid="R"),
                piece("L", [(-x, y) for x, y in SQUARE], {1: [(-110, 50)]}, pid="L"))
    live["SymmetricDataList"] = _linked("R", "L")
    target = data(piece("R", SQUARE, {1: [(130, 50)]}, pid="R"),
                  piece("L", [(-x, y) for x, y in SQUARE], {1: [(-130, 50)]}, pid="L"))
    p = aj.plan(live, target)
    assert set(p["rebuild"]) == {"L", "R"} and p["mirror_rebuild"] == {"R": "L"}
    assert p["mirror_only"] == [] and not p["unsupported"]


def test_one_sided_rebuild_rebuilds_the_mirror_too():
    """Only R's curve changed in the JSON: L is rebuilt as R's mirror, its stale JSON ignored."""
    l = piece("L", [(-x, y) for x, y in SQUARE], {1: [(-110, 50)]}, pid="L")
    live = data(piece("R", SQUARE, {1: [(110, 50)]}, pid="R"), l)
    live["SymmetricDataList"] = _linked("R", "L")
    p = aj.plan(live, data(piece("R", SQUARE, {1: [(130, 50)]}, pid="R"), copy.deepcopy(l)))
    assert p["mirror_rebuild"] == {"L": "R"} and "L" in p["rebuild"] and p["mirror_only"] == ["L"]


def test_pair_that_is_not_mirrored_is_rebuilt_unlinked():
    live = data(piece("R", SQUARE, {1: [(110, 50)]}, pid="R"),
                piece("L", [(-x, y) for x, y in SQUARE], {1: [(-110, 50)]}, pid="L"))
    live["SymmetricDataList"] = _linked("R", "L")
    target = data(piece("R", SQUARE, {1: [(130, 50)]}, pid="R"),
                  piece("L", [(-x, y) for x, y in SQUARE], {1: [(-120, 50)]}, pid="L"))
    p = aj.plan(live, target)
    assert p["mirror_rebuild"] == {} and any("link is lost" in n for n in p["notes"])
