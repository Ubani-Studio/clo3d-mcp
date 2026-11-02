"""Re-import a pattern JSON without losing what the JSON cannot hold.

ImportPatternJSON replaces the whole garment and drops everything that lives only in CLO:
fabrics and their assignment, 3D arrangement, layers, shrinkage, segment elastic and freeze.
reimport_pattern wraps the import so that nothing is lost by accident:

  1. Edit check: re-export the live garment and compare it with the JSON last imported in
     this folder. If someone edited in CLO since, stop and report the differences.
  2. Back up the project as _backup_before_<label>.zprj.
  3. Capture, per piece name: fabric (each used fabric exported to .zfab), arrangement,
     layer and shrinkage.
  4. Strip hidden outline copies into _reimport/<stem>.<label>.imported.json,
     import it and record it as the base for the next edit check.
  5. Restore, by piece name. Values captured from CLO win, so edits made in CLO survive;
     the state file (<pattern>.state.json, written by the draft script) fills in pieces CLO
     had no value for (new pieces, first import), overrides any key named in the piece's
     "force" list, and is the only source of segment elastic (CLO cannot read it back).
  6. Drape: freeze the listed pieces, simulate, unfreeze, simulate.

Graphics are captured before the import (style, piece, centre offset from the piece's bounding-box
centre, size) and placed back by piece name; rotation cannot be set through the API (reported).
Zippers have no API; the tool warns but cannot keep them.

State file format (every key optional):
{
  "fabrics": {"fleece": "/abs/path/Fleece.zfab"},
  "pieces": {
    "Waistband": {
      "fabric": "fleece",
      "elastic": [{"line_id": "AbC123", "length": 700.0, "strength": null}],
      "arrangement": {"point": "Body_Front_Waist", "x": 50, "y": 35, "z": 30,
                      "orientation": 180, "style": "Curved"},
      "shrinkage": {"width": 100, "height": 100},
      "layer": 0,
      "force": ["arrangement"]
    }
  },
  "drape": {"freeze": ["Waistband"], "steps": [300, 500]}
}
An elastic entry may give "line" (outline index) instead of "line_id".
"""

import json
import os
import re

from clo3d_mcp import graphics
from clo3d_mcp.apply_json import sample

REGISTRY = ".reimport_last.json"


def _polylen(pts):
    import math
    return sum(math.dist(pts[i], pts[i + 1]) for i in range(len(pts) - 1))


def strip_hidden_lines(src, dst):
    """Drop the closed outline copies CLO adds on every import (ShapeType 2, referenced by nothing)."""
    data = json.load(open(src, encoding="utf-8"))
    pats = data["PatternList"]
    ids = set()
    for p in pats:
        for sh in p.get("InternalLineList", []):
            if sh.get("ShapeType") == 2:
                ids.add(sh["ID"])
                ids.update(s["ID"] for s in sh.get("LineList", []))
    hits = set()

    def scan(obj):
        if isinstance(obj, str):
            if obj in ids:
                hits.add(obj)
        elif isinstance(obj, list):
            for v in obj:
                scan(v)
        elif isinstance(obj, dict):
            for k, v in obj.items():
                if k in ids:
                    hits.add(k)
                scan(v)
    for k, v in data.items():
        if k != "PatternList":
            scan(v)
    for p in pats:
        for k, v in p.items():
            if k != "InternalLineList":
                scan(v)
    removed = 0
    for p in pats:
        keep = [sh for sh in p.get("InternalLineList", []) if not (sh.get("ShapeType") == 2 and sh["ID"] not in hits)]
        removed += len(p.get("InternalLineList", [])) - len(keep)
        p["InternalLineList"] = keep
    json.dump(data, open(dst, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    return removed


def _outline_signature(data):
    """Per piece: outline edge lengths (mm, rounded), internal line count; plus seam pairs."""
    pieces = {}
    for p in data.get("PatternList", []):
        lens = []
        for l in p["ShapeInfo"]["LineList"]:
            pts = [(q["PointType"], (q["Position"]["x"], q["Position"]["y"])) for q in l["PointList"]]
            lens.append(round(_polylen(sample(pts))))
        internal = [s for s in p.get("InternalLineList", []) if not _is_outline_copy(p, s)]
        pieces[p["Name"]] = {"edges": lens, "internal": len(internal)}
    owner = {}
    for p in data.get("PatternList", []):
        for shape in [p["ShapeInfo"]] + p.get("InternalLineList", []):
            for l in shape.get("LineList", []):
                owner[l["ID"]] = p["Name"]
    seams = sorted(
        "+".join(sorted({owner.get(pr[s]["LineID"], "?") for s in ("First", "Second")}))
        for g in data.get("SeamLinePairGroupList", []) for pr in g["PairList"])
    return pieces, seams


def _is_outline_copy(piece, shape):
    """A closed internal shape that sits on the outline: the copy CLO adds on every import."""
    if not shape.get("IsClosed"):
        return False
    outline = {(round(q["Position"]["x"]), round(q["Position"]["y"]))
               for l in piece["ShapeInfo"]["LineList"] for q in l["PointList"]}
    starts = {(round(l["PointList"][0]["Position"]["x"]), round(l["PointList"][0]["Position"]["y"]))
              for l in shape.get("LineList", [])}
    return bool(starts) and len(starts & outline) / len(starts) > 0.5


def _compare(base, live, tol=2):
    bp, bs = _outline_signature(base)
    lp, ls = _outline_signature(live)
    diffs = []
    for name in sorted(set(bp) | set(lp)):
        if name not in lp:
            diffs.append(f"{name}: in the last import, missing in CLO now")
        elif name not in bp:
            diffs.append(f"{name}: added in CLO since the last import")
        else:
            a, b = bp[name]["edges"], lp[name]["edges"]
            if len(a) != len(b):
                diffs.append(f"{name}: {len(a)} edges at last import, {len(b)} now")
            else:
                for i, (x, y) in enumerate(zip(a, b)):
                    if abs(x - y) > tol:
                        diffs.append(f"{name}: edge {i} was {x} mm, now {y} mm")
            if bp[name]["internal"] != lp[name]["internal"]:
                diffs.append(f"{name}: internal lines {bp[name]['internal']} -> {lp[name]['internal']}")
    if bs != ls:
        diffs.append(f"seams: {len(bs)} at last import, {len(ls)} now (or sewn between different pieces)")
    return diffs



def _api(send, module, function, *args):
    return send("call_api", {"module": module, "function": function, "args": list(args)})["result"]

def _piece_names(send):
    return [p["name"] for p in send("get_pattern_list")["patterns"]]

def _point_indices(send):
    rows = _api(send, "pattern_api", "GetArrangementList")
    if isinstance(rows, str):
        rows = json.loads(rows)
    return {r["ArrangementName"]: int(r["ArrangementIndex"]) for r in rows}


def _project_key(send) -> str:
    """The open project's file path, which keys the last-import record: a record from one project
    must never pass the edit check of another. Unsaved projects share "<unsaved>"."""
    try:
        path = (send("get_project_info", {}) or {}).get("project_path")
    except Exception:
        path = None
    if not isinstance(path, str) or not path or path == "NULL":
        return "<unsaved>"
    return os.path.abspath(path)


def run(send, json_path: str, state_path: str | None = None, label: str = "change",
        base_json: str | None = None, force: bool = False, drape: bool = True,
        save_as: str | None = None) -> dict:
    """See the module docstring. send(command, params) talks to the CLO plug-in."""
    def api(module, function, *args):
        return _api(send, module, function, *args)

    json_path = os.path.abspath(json_path)
    folder = os.path.dirname(json_path)
    work = os.path.join(folder, "_reimport")
    os.makedirs(work, exist_ok=True)
    stem = os.path.splitext(json_path)[0]
    label = re.sub(r"[^A-Za-z0-9_.-]", "_", label) or "change"
    if state_path is None and os.path.exists(stem + ".state.json"):
        state_path = stem + ".state.json"
    state = json.load(open(state_path)) if state_path else {}
    report = {"json": json_path, "state": state_path, "warnings": [], "errors": []}
    reg_path = os.path.join(folder, REGISTRY)
    registry = json.load(open(reg_path)) if os.path.exists(reg_path) else {}

    # 1. edit check
    live_path = os.path.join(work, f"live_before_{label}.json")
    if os.path.exists(live_path):
        os.remove(live_path)
    api("pattern_api", "ExportPatternJSON", live_path)
    live = json.load(open(live_path)) if os.path.exists(live_path) else {"PatternList": []}
    project = _project_key(send)
    base = base_json or registry.get("by_project", {}).get(project)
    if base and os.path.exists(base):
        diffs = _compare(json.load(open(base)), live)
        report["edit_check"] = {"base": base, "differences": diffs}
        if diffs and not force:
            report["status"] = "blocked"
            report["message"] = ("The garment in CLO differs from the JSON last imported. Fold these "
                                 "edits into the new JSON (live export saved at live_path), or pass force=True.")
            report["live_path"] = live_path
            return report
    else:
        report["edit_check"] = {"base": None, "differences": []}
        if live.get("PatternList") and not force:
            report["status"] = "blocked"
            report["message"] = ("No record of the last import here, so CLO edits cannot be ruled out. "
                                 "Pass base_json, or force=True after checking live_path.")
            report["live_path"] = live_path
            return report
        report["warnings"].append("No base JSON to compare against; the edit check was skipped.")

    # 2. backup (never overwrite an earlier one: it may be the only copy of that state)
    backup = os.path.join(folder, f"_backup_before_{label}.zprj")
    n = 2
    while os.path.exists(backup):
        backup = os.path.join(folder, f"_backup_before_{label}_{n}.zprj")
        n += 1
    send("save_file", {"file_path": backup})
    report["backup"] = backup

    # 3. capture (first piece of each name wins, matching the restore)
    names = _piece_names(send)
    captured, fabric_files, fabric_names = {}, {}, {}
    for i, name in enumerate(names):
        if name in captured:
            continue
        fab = api("fabric_api", "GetFabricIndexForPattern", i)
        shr = api("pattern_api", "GetShrinkagePercentage", i)
        captured[name] = {
            "fabric": fab,
            "arrangement": api("pattern_api", "GetArrangementOfPattern", i),
            "layer": api("pattern_api", "GetPatternLayer", i),
            "shrinkage": {"width": float(shr["Width"]), "height": float(shr["Height"])},
        }
        if isinstance(fab, int) and fab >= 0 and fab not in fabric_files:
            out = os.path.join(work, f"fabric_{fab}.zfab")
            res = api("fabric_api", "ExportFabric", out, fab)
            path = res if isinstance(res, str) and res else out
            if os.path.exists(path):
                fabric_files[fab] = path
                fabric_names[fab] = api("fabric_api", "GetFabricName", fab)
            else:
                report["warnings"].append(f"Fabric {fab} could not be exported; pieces using it keep the default.")
    if len(set(names)) != len(names):
        report["warnings"].append("Duplicate piece names; only the first of each name is captured and restored.")
    gapi = lambda f, *a: api("utility_api", f, *a)
    live_by_name = {}
    for q in live.get("PatternList", []):
        live_by_name.setdefault(q["Name"], q)
    graphics_before, gwarn = graphics.capture(gapi, names,
                                              bbox_of=lambda n: graphics.bbox_from_piece(live_by_name[n], sample))
    report["warnings"].extend(gwarn)

    # 4. strip hidden copies into an immutable copy, import it, record it at once
    imported = os.path.join(work, os.path.basename(stem) + f".{label}.imported.json")
    try:
        strip_hidden_lines(json_path, imported)
    except Exception as e:
        report["status"] = "error"
        report["message"] = f"stripping hidden lines failed: {e}"
        return report
    if not api("pattern_api", "ImportPatternJSON", imported):
        report["status"] = "error"
        report["message"] = "ImportPatternJSON returned False; the garment may be unchanged. Backup: " + backup
        return report
    report["imported"] = imported
    registry.pop("last_import", None)        # pre-2026-11-01 single record: it matched any project
    # ImportPatternJSON leaves CLO with an untitled project (path "NULL"), so the next import in this
    # session finds the record under "<unsaved>"; the path key serves once the project is reopened.
    registry.setdefault("by_project", {})[project] = imported
    registry["by_project"]["<unsaved>"] = imported
    if save_as:
        registry["by_project"][os.path.abspath(save_as)] = imported
    json.dump(registry, open(reg_path, "w"), indent=1)

    # 5. restore
    new_names = _piece_names(send)
    index = {}
    for i, n in enumerate(new_names):
        index.setdefault(n, i)
    report["pieces_new"] = [n for n in index if n not in captured]
    report["pieces_dropped"] = [n for n in captured if n not in index]

    fabric_index = {}                        # old index or state fabric name -> new index
    for old, path in fabric_files.items():
        try:
            fabric_index[old] = send("add_fabric", {"file_path": path})["fabric_index"]
            if fabric_names.get(old):
                api("fabric_api", "SetFabricName", fabric_index[old], fabric_names[old])
        except Exception as e:
            report["errors"].append(f"re-adding fabric {fabric_names.get(old, old)}: {e}")

    def state_fabric(fname):
        if fname not in fabric_index:
            path = state.get("fabrics", {}).get(fname)
            if not path:
                raise KeyError(f"fabric {fname!r} is not in the state file's fabrics")
            fabric_index[fname] = send("add_fabric", {"file_path": path})["fabric_index"]
        return fabric_index[fname]

    def missing(key, v):
        """True when CLO had nothing worth keeping for this key (unset or CLO's default)."""
        if v is None:
            return True
        if key == "fabric":
            return not isinstance(v, int) or v < 0 or v not in fabric_files
        if key == "arrangement":
            return not v.get("ArrangementName")
        if key == "layer":
            return v == 0
        if key == "shrinkage":
            return v["width"] == 100 and v["height"] == 100
        return False

    sp = state.get("pieces", {})
    points = None
    lines_of = {p["Name"]: [l["ID"] for l in p["ShapeInfo"]["LineList"]]
                for p in json.load(open(imported))["PatternList"]}
    restored = {}
    for name, i in index.items():
        cap, want = captured.get(name, {}), sp.get(name, {})
        force_keys = set(want.get("force", []))

        def pick(key):
            if key in want and (key in force_keys or missing(key, cap.get(key))):
                return want[key], "state"
            return (None if missing(key, cap.get(key)) else cap[key]), "clo"
        done = []
        steps = []
        try:
            fab, src = pick("fabric")
            if fab is not None:
                steps.append("fabric")
                fab = state_fabric(fab) if src == "state" else fabric_index.get(fab)
                if fab is not None:
                    api("fabric_api", "AssignFabricToPattern", fab, i, 3)
                    done.append("fabric")

            arr, src = pick("arrangement")
            if arr and src == "clo":
                arr = {"point": arr.get("ArrangementName"), "x": arr.get("ArrangementOffsetX"),
                       "y": arr.get("ArrangementOffsetY"), "z": arr.get("ArrangementOffsetZ"),
                       "orientation": arr.get("ArrangementOrientation"), "style": arr.get("ArrangementType")}
            if arr and arr.get("point"):
                steps.append("arrangement")
                points = points or _point_indices(send)
                if arr["point"] in points:
                    api("pattern_api", "SetArrangement", i, points[arr["point"]])
                    if None not in (arr.get("x"), arr.get("y"), arr.get("z")):
                        api("pattern_api", "SetArrangementPosition", i, round(float(arr["x"])),
                            round(float(arr["y"])), round(float(arr["z"])))
                    if arr.get("orientation") is not None:
                        api("pattern_api", "SetArrangementOrientation", i, round(float(arr["orientation"])))
                    if arr.get("style"):
                        api("pattern_api", "SetArrangementShapeStyle", i, arr["style"])
                    done.append("arrangement")
                else:
                    report["warnings"].append(f"{name}: arrangement point {arr['point']!r} not on this avatar")

            layer = pick("layer")[0]
            if layer is not None:
                steps.append("layer")
                api("pattern_api", "SetPatternLayer", i, int(layer))
                done.append("layer")

            shr = pick("shrinkage")[0]
            if shr is not None:
                steps.append("shrinkage")
                api("pattern_api", "SetWidthShrinkagePercentage", i, float(shr.get("width", 100)))
                api("pattern_api", "SetHeightShrinkagePercentage", i, float(shr.get("height", 100)))
                done.append("shrinkage")

            for e in want.get("elastic", []):
                steps.append("elastic")
                if "line_id" in e:
                    ids = lines_of.get(name, [])
                    if e["line_id"] not in ids:
                        raise KeyError(f"elastic line {e['line_id']!r} is not an outline line of {name}")
                    li = ids.index(e["line_id"])
                else:
                    li = int(e["line"])
                api("pattern_api", "SetPatternPieceElastic", i, li, True)
                api("pattern_api", "SetPatternPieceElasticTotalLength", i, li, float(e["length"]))
                if e.get("strength") is not None:
                    api("pattern_api", "SetPatternPieceElasticStrength", i, li, float(e["strength"]))
                done.append(f"elastic line {li}")
        except Exception as e:
            report["errors"].append(f"{name}: {steps[-1] if steps else 'restore'} failed: {e}")
        restored[name] = done
    report["restored"] = restored
    if graphics_before:
        imp = {q["Name"]: q for q in json.load(open(imported))["PatternList"]}
        now = {}
        for i, n in enumerate(_piece_names(send)):
            now.setdefault(n, i)
        done, gwarn = graphics.restore(gapi, [g for g in graphics_before if g["piece"] in imp], now,
                                       lambda n: graphics.bbox_from_piece(imp[n], sample))
        report["graphics_restored"] = done
        report["warnings"].extend(gwarn)
        lost = sorted({g["piece"] for g in graphics_before if g["piece"] not in imp})
        if lost:
            report["warnings"].append(f"graphics on pieces no longer in the JSON were not restored: {lost}")
    report["warnings"].append("Segment elastic cannot be read from CLO: only the state file's elastic was "
                              "applied. Zippers are not restored; re-place them in CLO.")

    # 6. drape (always unfreeze, even if a simulation fails)
    if drape:
        d = state.get("drape", {})
        steps = [int(s) for s in d.get("steps", [300, 500])] or [300, 500]
        frozen = [index[n] for n in d.get("freeze", []) if n in index]
        try:
            for i in frozen:
                api("pattern_api", "SetPatternFreeze", i, True)
            send("simulate", {"steps": steps[0]})
        except Exception as e:
            report["errors"].append(f"drape (frozen phase): {e}")
        finally:
            for i in frozen:
                try:
                    api("pattern_api", "SetPatternFreeze", i, False)
                except Exception as e:
                    report["errors"].append(f"unfreezing {new_names[i]}: {e}")
        try:
            for s in steps[1:]:
                send("simulate", {"steps": s})
        except Exception as e:
            report["errors"].append(f"drape: {e}")
        report["draped"] = {"frozen_first": [new_names[i] for i in frozen], "steps": steps}

    if save_as:
        send("save_file", {"file_path": save_as})
        report["saved"] = save_as
    report["status"] = "partial" if report["errors"] else "ok"
    return report
