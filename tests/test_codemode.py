"""Code mode: a script drives the tools, only its output comes back, and the sandbox refuses escapes."""

from mcp.server.fastmcp import FastMCP

from clo3d_mcp import codemode


def server():
    mcp = FastMCP("t")
    sent = []

    @mcp.tool()
    def get_pattern_list() -> dict:
        """List the pieces."""
        sent.append("list")
        return {"patterns": [{"index": 0, "name": "Front"}, {"index": 1, "name": "Back"}]}

    @mcp.tool()
    def set_pattern_name(pattern_index: int, name: str = "x") -> dict:
        """Rename a piece.

        Args:
            pattern_index: Which piece.
            name: New name.
        """
        sent.append(("rename", pattern_index, name))
        return {"ok": True}

    codemode.register(mcp)
    return mcp, sent


def names(mcp):
    return {t.name for t in mcp._tool_manager.list_tools()}


def test_registers_both_tools():
    mcp, _ = server()
    assert {"run_code", "get_code_api"} <= names(mcp)


def test_api_lists_signatures_without_the_code_tools():
    mcp, _ = server()
    out = codemode.api_listing(mcp)
    assert out["count"] == 2
    assert "clo.set_pattern_name(pattern_index: int, name: str = 'x')" in out["api"]
    assert "run_code" not in out["api"]


def test_api_filter_adds_full_docs():
    mcp, _ = server()
    out = codemode.api_listing(mcp, "rename")
    assert out["count"] == 1 and "Which piece." in out["api"]


def test_script_chains_calls_and_returns_only_output_and_result():
    mcp, sent = server()
    code = (
        'pieces = clo.get_pattern_list()["patterns"]\n'
        'for p in pieces:\n'
        '    clo.set_pattern_name(p["index"], "F-" + p["name"])\n'
        'print(len(pieces), "renamed")\n'
        'result = {"n": len(pieces)}\n'
    )
    out = codemode.execute(mcp, code)
    assert out["ok"] and out["output"].strip() == "2 renamed"
    assert out["result"] == {"n": 2} and out["calls"] == 3
    assert ("rename", 1, "F-Back") in sent


def test_error_reports_line_and_keeps_output_so_far():
    mcp, _ = server()
    out = codemode.execute(mcp, 'print("before")\nclo.set_pattern_name()\n')
    assert not out["ok"] and out["output"].strip() == "before"
    assert "TypeError" in out["error"] and "line 2" in out["error"]


def test_syntax_error_is_reported_not_raised():
    mcp, _ = server()
    assert not codemode.execute(mcp, "def (:")["ok"]


def test_sandbox_refuses_escapes():
    mcp, sent = server()
    for code in (
        "import os",
        "open('/etc/passwd')",
        "().__class__.__bases__",
        "eval('1')",
        "getattr(clo, 'x')",
        "clo.run_code('1')",
    ):
        out = codemode.execute(mcp, code)
        assert not out["ok"], code
    assert sent == []


def test_safe_imports_work():
    mcp, _ = server()
    out = codemode.execute(mcp, "import math\nresult = math.floor(2.7)")
    assert out["ok"] and out["result"] == 2


def test_deadline_stops_further_calls():
    mcp, sent = server()
    out = codemode.execute(mcp, "clo.get_pattern_list()", timeout=-1)
    assert not out["ok"] and "timeout" in out["error"] and sent == []


def test_long_output_is_cut():
    mcp, _ = server()
    out = codemode.execute(mcp, "print('x' * 50000)")
    assert len(out["output"]) < codemode.MAX_OUTPUT + 200 and "cut" in out["output"]


def test_extension_tools_are_in_the_api():
    from clo3d_mcp.extensions import load_extensions

    mcp, _ = server()
    # an extension registered before code mode shows up in clo.*
    @mcp.tool()
    def house_tool() -> dict:
        """House rule."""
        return {"house": True}

    assert codemode.execute(mcp, "result = clo.house_tool()")["result"] == {"house": True}
    assert load_extensions  # imported to confirm the hook exists alongside code mode
