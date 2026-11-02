"""Capture the graphics placed on pattern pieces and put them back after the pieces are recreated
(apply_pattern_json rebuild, reimport_pattern). Verified live on CLO 2026.1, 2026-11-01:

  GetGraphicStyleListWithIndex()                      styles as [{"Index", "Name"}] (GetGraphicStyleCount
                                                      returns 0 even when styles exist, so it is not used)
  GetGraphicStylePatternPieceIndices(style)           pieces the style is placed on
  GetGraphicStylePlacementPoints(0, style, piece, True)
                                                      centre and corners in mm, relative to the centre of
                                                      the piece's bounding box, y up
  GetGraphicStyleDimensionsOnPattern(0, style, piece) width and height on that piece
  AddGraphicStyleToPatternV2(piece, style, x, y, w, h, 0, 0.0, 0.0)
                                                      places it; x from the bounding box's left edge, y down
                                                      from its top edge; the height follows the image aspect
  SetGraphicStylePositionOnPattern(0, style, piece, cx, cy)   moves its centre (same frame as the read)
  SetGraphicStyleDimensionsOnPattern(0, style, piece, w, h)   exact size

Graphics keep their place in pattern coordinates when the piece is reshaped (if the old outline is
known), else their offset from the bounding-box centre.

Limits: rotation cannot be set through the API (rotated graphics are reported, placed unrotated), and
calls address one (style, piece) pair, so a style placed twice on one piece is restored once (reported).
"""

import json
import math


def _styles(api) -> dict:
    rows = api("GetGraphicStyleListWithIndex")
    rows = json.loads(rows) if isinstance(rows, str) else (rows or [])
    return {int(r["Index"]): r["Name"] for r in rows}


def capture(api, piece_names: list[str], only: set | None = None, bbox_of=None) -> tuple[list[dict], list[str]]:
    """Placements on pieces (by name; `only` limits which pieces). bbox_of(name) -> the piece's
    bounding box now; with it the centre is also kept in pattern coordinates ("at"), so a restore
    on a reshaped piece keeps the graphic where it was rather than at the same offset from a moved
    bounding-box centre. Returns (entries, warnings)."""
    entries, warnings = [], []
    try:
        styles = _styles(api)
    except Exception as e:
        return [], [f"graphics could not be read: {e}"]
    seen_pairs = 0
    for st, sname in styles.items():
        try:
            on = api("GetGraphicStylePatternPieceIndices", st) or []
        except Exception as e:
            warnings.append(f"graphic {sname!r}: pieces could not be read: {e}")
            continue
        for pi in on:
            if not (0 <= pi < len(piece_names)):
                continue
            name = piece_names[pi]
            if only is not None and name not in only:
                continue
            seen_pairs += 1
            try:
                pl = api("GetGraphicStylePlacementPoints", 0, st, pi, True)
                dims = api("GetGraphicStyleDimensionsOnPattern", 0, st, pi)
            except Exception as e:
                warnings.append(f"{name}: graphic {sname!r} placement could not be read: {e}")
                continue
            corners = [(c["x"], c["y"]) for c in pl.get("corners", [])]
            angle = math.degrees(math.atan2(corners[1][1] - corners[0][1], corners[1][0] - corners[0][0])) \
                if len(corners) > 1 else 0.0
            entry = {"piece": name, "style": st, "style_name": sname,
                     "center": (pl["center"]["x"], pl["center"]["y"]),
                     "width": dims["width"], "height": dims["height"], "angle": round(angle, 2)}
            if bbox_of is not None:
                try:
                    minx, miny, maxx, maxy = bbox_of(name)
                    entry["at"] = ((minx + maxx) / 2 + entry["center"][0], (miny + maxy) / 2 + entry["center"][1])
                except Exception:
                    pass
            entries.append(entry)
    try:
        total = api("GetTotalGraphicItemQuantity")
        if only is None and isinstance(total, int) and total > seen_pairs:
            warnings.append(f"{total} graphics placed but {seen_pairs} style/piece pairs found: a style placed "
                            f"more than once on one piece is restored once")
    except Exception:
        pass
    return entries, warnings


def restore(api, entries: list[dict], index_of: dict, bbox_of) -> tuple[list[str], list[str]]:
    """Place captured graphics on the pieces now named the same. bbox_of(name) -> (minx, miny, maxx, maxy)
    of the piece as it is now. Returns (restored descriptions, warnings)."""
    done, warnings = [], []
    try:
        by_name = {v: k for k, v in _styles(api).items()}
    except Exception as e:
        return [], [f"graphics could not be restored: {e}"]
    for e in entries:
        name, sname = e["piece"], e["style_name"]
        st = by_name.get(sname, e["style"])
        pi = index_of.get(name)
        if pi is None:
            warnings.append(f"{name}: piece is gone; graphic {sname!r} not restored")
            continue
        minx, miny, maxx, maxy = bbox_of(name)
        if "at" in e:                             # same place in pattern coordinates
            cx, cy = e["at"][0] - (minx + maxx) / 2, e["at"][1] - (miny + maxy) / 2
        else:
            cx, cy = e["center"]
        try:
            on = api("GetGraphicStylePatternPieceIndices", st) or []
            if pi not in on:                      # e.g. not carried by a mirror copy
                x = cx + (maxx - minx) / 2
                y = (maxy - miny) / 2 - cy
                r = api("AddGraphicStyleToPatternV2", pi, st, float(x), float(y),
                        float(e["width"]), float(e["height"]), 0, 0.0, 0.0)
                if '"failure"' in str(r) or "Failed" in str(r):
                    warnings.append(f"{name}: graphic {sname!r} could not be placed: {r}")
                    continue
            api("SetGraphicStylePositionOnPattern", 0, st, pi, float(cx), float(cy))
            api("SetGraphicStyleDimensionsOnPattern", 0, st, pi, float(e["width"]), float(e["height"]))
        except Exception as ex:
            warnings.append(f"{name}: graphic {sname!r} could not be restored: {ex}")
            continue
        done.append(f"{name}: {sname}")
        if abs(e["angle"]) > 0.5:
            warnings.append(f"{name}: graphic {sname!r} was rotated {e['angle']:.0f} degrees; the API cannot "
                            f"rotate graphics, so it was placed unrotated. Rotate it in CLO.")
    return done, warnings


def bbox_from_piece(piece, sample) -> tuple[float, float, float, float]:
    """Bounding box of a pattern-JSON piece's outline (sample: a line -> points function)."""
    pts = []
    for ln in piece["ShapeInfo"]["LineList"]:
        line = [(q["PointType"], (q["Position"]["x"], q["Position"]["y"])) for q in ln["PointList"]]
        pts.extend(sample(line))
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    return min(xs), min(ys), max(xs), max(ys)
