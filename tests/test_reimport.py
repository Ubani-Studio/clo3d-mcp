"""reimport: edit check blocks over-writing CLO edits; hidden outline copies are stripped (no CLO needed)."""

import json

from clo3d_mcp import reimport


def piece(name, w, h, extra_internal=()):
    pts = [(0, 0), (w, 0), (w, h), (0, h)]
    lines = [{"ID": f"{name}{k}", "PointList": [
        {"PointType": "Straight", "Position": {"x": float(a[0]), "y": float(a[1])}},
        {"PointType": "Straight", "Position": {"x": float(b[0]), "y": float(b[1])}}]}
        for k, (a, b) in enumerate(zip(pts, pts[1:] + pts[:1]))]
    copy = {"ID": f"{name}copy", "ShapeType": 2, "IsClosed": True,
            "LineList": [dict(l, ID=l["ID"] + "c") for l in lines]}
    return {"Name": name, "ID": name, "ShapeInfo": {"LineList": lines},
            "InternalLineList": [copy, *extra_internal]}


def test_strip_hidden_lines_keeps_real_and_referenced(tmp_path):
    dart = {"ID": "dart", "ShapeType": 1, "IsClosed": True, "LineList": []}
    d = {"PatternList": [piece("A", 100, 200, [dart])], "SeamLinePairGroupList": []}
    src, dst = tmp_path / "a.json", tmp_path / "b.json"
    src.write_text(json.dumps(d))
    assert reimport.strip_hidden_lines(str(src), str(dst)) == 1
    out = json.loads(dst.read_text())
    assert [s["ID"] for s in out["PatternList"][0]["InternalLineList"]] == ["dart"]


def test_blocks_when_clo_was_edited(tmp_path):
    base = {"PatternList": [piece("A", 100, 200)], "SeamLinePairGroupList": []}
    live = {"PatternList": [piece("A", 100, 260)], "SeamLinePairGroupList": []}   # user lengthened it
    (tmp_path / "base.json").write_text(json.dumps(base))
    (tmp_path / "new.json").write_text(json.dumps(base))
    sent = []

    def send(cmd, params=None):
        sent.append((cmd, params))
        if params and params.get("function") == "ExportPatternJSON":
            open(params["args"][0], "w").write(json.dumps(live))
            return {"result": True}
        return {"result": None}

    r = reimport.run(send, str(tmp_path / "new.json"), base_json=str(tmp_path / "base.json"))
    assert r["status"] == "blocked"
    assert any("edge 1 was 200 mm, now 260 mm" in d for d in r["edit_check"]["differences"])
    assert not any(p and p.get("function") == "ImportPatternJSON" for _, p in sent)


def test_blocks_without_any_record(tmp_path):
    live = {"PatternList": [piece("A", 100, 200)], "SeamLinePairGroupList": []}
    (tmp_path / "new.json").write_text(json.dumps(live))

    def send(cmd, params=None):
        if params and params.get("function") == "ExportPatternJSON":
            open(params["args"][0], "w").write(json.dumps(live))
        return {"result": True}
    r = reimport.run(send, str(tmp_path / "new.json"))
    assert r["status"] == "blocked"


def test_record_from_another_project_does_not_count(tmp_path):
    """The last-import record is per project: project B is not checked against A's import."""
    live = {"PatternList": [piece("A", 100, 200)], "SeamLinePairGroupList": []}
    (tmp_path / "new.json").write_text(json.dumps(live))
    (tmp_path / "a_import.json").write_text(json.dumps(live))
    (tmp_path / reimport.REGISTRY).write_text(json.dumps(
        {"by_project": {"/projects/A.zprj": str(tmp_path / "a_import.json")}}))

    def send(cmd, params=None):
        if cmd == "get_project_info":
            return {"project_path": "/projects/B.zprj"}
        if params and params.get("function") == "ExportPatternJSON":
            open(params["args"][0], "w").write(json.dumps(live))
        return {"result": True}
    r = reimport.run(send, str(tmp_path / "new.json"))
    assert r["status"] == "blocked"
    assert r["edit_check"]["base"] is None


def test_record_survives_the_untitled_project_after_import(tmp_path):
    """After an import CLO reports no project path; the next import still finds its record."""
    d = {"PatternList": [piece("A", 100, 200)], "SeamLinePairGroupList": []}
    (tmp_path / "new.json").write_text(json.dumps(d))
    path = {"p": "/projects/A.zprj"}

    def send(cmd, params=None):
        if cmd == "get_project_info":
            return {"project_path": path["p"]}
        if cmd == "get_pattern_list":
            return {"patterns": [{"name": "A"}]}
        if params and params.get("function") == "ExportPatternJSON":
            open(params["args"][0], "w").write(json.dumps(d))
        f = (params or {}).get("function")
        if f == "ImportPatternJSON":
            path["p"] = "NULL"
        if f == "GetShrinkagePercentage":
            return {"result": {"Width": 100.0, "Height": 100.0}}
        if f in ("GetFabricIndexForPattern", "GetArrangementOfPattern", "GetPatternLayer"):
            return {"result": -1}
        return {"result": True}
    reimport.run(send, str(tmp_path / "new.json"), base_json=str(tmp_path / "new.json"), drape=False)
    reg = json.loads((tmp_path / reimport.REGISTRY).read_text())["by_project"]
    assert set(reg) == {"/projects/A.zprj", "<unsaved>"}
    r = reimport.run(send, str(tmp_path / "new.json"), drape=False)
    assert r["edit_check"]["base"] == reg["<unsaved>"]
