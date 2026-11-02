"""graphics: capture placements and restore them on recreated pieces (fake CLO, no app needed)."""

import json

from clo3d_mcp import graphics
from clo3d_mcp.apply_json import sample


class FakeCLO:
    """Graphics as CLO reports them: centre relative to the piece's bounding-box centre, y up;
    AddGraphicStyleToPatternV2 takes x from the left edge and y down from the top edge."""

    def __init__(self, bboxes):
        self.bboxes = bboxes                     # piece index -> (minx, miny, maxx, maxy)
        self.placed = {}                         # (style, piece) -> {"center", "w", "h"}
        self.calls = []

    def __call__(self, f, *a):
        self.calls.append((f, a))
        if f == "GetGraphicStyleListWithIndex":
            return json.dumps([{"Index": 0, "Name": "logo"}])
        if f == "GetGraphicStylePatternPieceIndices":
            return sorted(p for s, p in self.placed if s == a[0])
        if f == "GetGraphicStylePlacementPoints":
            g = self.placed[(a[1], a[2])]
            (cx, cy), w, h = g["center"], g["w"], g["h"]
            return {"center": {"x": cx, "y": cy}, "corners": [
                {"x": cx - w / 2, "y": cy - h / 2}, {"x": cx + w / 2, "y": cy - h / 2},
                {"x": cx + w / 2, "y": cy + h / 2}, {"x": cx - w / 2, "y": cy + h / 2}]}
        if f == "GetGraphicStyleDimensionsOnPattern":
            g = self.placed[(a[1], a[2])]
            return {"width": g["w"], "height": g["h"]}
        if f == "GetTotalGraphicItemQuantity":
            return len(self.placed)
        if f == "AddGraphicStyleToPatternV2":
            pi, st, x, y, w, h = a[:6]
            minx, miny, maxx, maxy = self.bboxes[pi]
            cx, cy = x - (maxx - minx) / 2, (maxy - miny) / 2 - y
            self.placed[(st, pi)] = {"center": (cx, cy), "w": w, "h": w * 0.6}   # aspect kept
            return '{"status":"success"}'
        if f == "SetGraphicStylePositionOnPattern":
            self.placed[(a[1], a[2])]["center"] = (a[3], a[4])
            return True
        if f == "SetGraphicStyleDimensionsOnPattern":
            self.placed[(a[1], a[2])].update(w=a[3], h=a[4])
            return True
        raise AssertionError(f"unexpected call {f}")


def test_capture_and_restore_on_a_recreated_piece():
    clo = FakeCLO({0: (0, 0, 400, 300), 1: (0, 0, 400, 300)})
    clo.placed[(0, 0)] = {"center": (-100.0, 50.0), "w": 150.0, "h": 40.0}
    entries, warn = graphics.capture(clo, ["A", "B"])
    assert warn == [] and entries == [{"piece": "A", "style": 0, "style_name": "logo", "center": (-100.0, 50.0),
                                       "width": 150.0, "height": 40.0, "angle": 0.0}]
    # piece A recreated at index 5, larger than before
    clo.placed.clear()
    clo.bboxes[5] = (1000, 0, 1500, 360)
    done, warn = graphics.restore(clo, entries, {"A": 5}, lambda n: (1000, 0, 1500, 360))
    assert done == ["A: logo"] and warn == []
    assert clo.placed[(0, 5)] == {"center": (-100.0, 50.0), "w": 150.0, "h": 40.0}


def test_only_limits_capture_and_missing_pieces_are_reported():
    clo = FakeCLO({0: (0, 0, 100, 100), 1: (0, 0, 100, 100)})
    clo.placed[(0, 0)] = {"center": (0.0, 0.0), "w": 50.0, "h": 30.0}
    clo.placed[(0, 1)] = {"center": (5.0, 5.0), "w": 50.0, "h": 30.0}
    entries, _ = graphics.capture(clo, ["A", "B"], only={"B"})
    assert [e["piece"] for e in entries] == ["B"]
    done, warn = graphics.restore(clo, entries, {}, lambda n: (0, 0, 1, 1))
    assert done == [] and "piece is gone" in warn[0]


def test_bbox_from_piece():
    pc = {"ShapeInfo": {"LineList": [
        {"PointList": [{"PointType": "Straight", "Position": {"x": 0, "y": 0}},
                       {"PointType": "Straight", "Position": {"x": 200, "y": 0}}]},
        {"PointList": [{"PointType": "Straight", "Position": {"x": 200, "y": 0}},
                       {"PointType": "Polyline", "Position": {"x": 260, "y": 75}},
                       {"PointType": "Straight", "Position": {"x": 200, "y": 150}}]},
        {"PointList": [{"PointType": "Straight", "Position": {"x": 200, "y": 150}},
                       {"PointType": "Straight", "Position": {"x": 0, "y": 0}}]}]}}
    minx, miny, maxx, maxy = graphics.bbox_from_piece(pc, sample)
    assert (minx, miny, maxy) == (0, 0, 150) and 255 < maxx <= 260


def test_restore_keeps_the_place_in_pattern_coordinates():
    """The piece got 100 mm longer at the bottom: the graphic stays where it was, not mid-bbox."""
    clo = FakeCLO({0: (0, 0, 400, 300)})
    clo.placed[(0, 0)] = {"center": (0.0, 100.0), "w": 100.0, "h": 60.0}        # at (200, 250)
    entries, _ = graphics.capture(clo, ["A"], bbox_of=lambda n: (0, 0, 400, 300))
    assert entries[0]["at"] == (200.0, 250.0)
    clo.placed.clear()
    clo.bboxes[3] = (0, -100, 400, 300)
    graphics.restore(clo, entries, {"A": 3}, lambda n: (0, -100, 400, 300))
    assert clo.placed[(0, 3)]["center"] == (0.0, 150.0)                          # still at y 250
