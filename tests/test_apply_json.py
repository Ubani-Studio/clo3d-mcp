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


def test_curve_reshaped_alone_is_unsupported():
    live = piece("A", SQUARE, curve={0: [(50, -20)]})
    tgt = piece("A", SQUARE, curve={0: [(50, -45)]})
    p = aj.plan(data(live), data(tgt))
    assert any("curve differs" in u for u in p["unsupported"])


def test_structure_change_is_unsupported():
    p = aj.plan(data(piece("A", SQUARE)), data(piece("A", SQUARE, curve={0: [(50, -20)]})))
    assert any("curve points" in u for u in p["unsupported"])
    p = aj.plan(data(piece("A", SQUARE)), data(piece("A", SQUARE + [(-20, 50)])))
    assert any("edges in CLO" in u for u in p["unsupported"])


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
