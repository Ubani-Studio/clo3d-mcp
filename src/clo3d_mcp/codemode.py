"""Code mode: let the model write one script against the tools instead of calling them one by one.

Cloudflare's "Code Mode" write-up (https://blog.cloudflare.com/code-mode/) makes two points that
fit CLO3D well. Models write better code against an API than they emit tool calls, and a chain of
calls wastes tokens when every intermediate result has to pass through the model just to be copied
into the next call. Renaming 40 pieces, grading a size run or sweeping fabrics over every piece is
dozens of round trips as tool calls and one script as code.

Two tools come out of this:

  get_code_api(contains=None)  the registered tools as Python signatures: the typed API the script
                               is written against. Filter it; the full listing is only names and
                               one-line summaries, so it stays small as extensions add tools.
  run_code(code)               run a script with every tool bound as clo.<tool_name>(...). Only what
                               the script prints, plus its `result` variable, comes back.

Every tool, built-in and extension, is exposed automatically, so nothing here needs updating when
a tool is added. The two code-mode tools are left out of the API so a script cannot recurse.

This is a guard rail, not a security boundary. The script runs in the server process with
restricted builtins (no open, eval, getattr or arbitrary imports) and a deadline checked on every
clo call. That is the same trust as call_clo_api, which can already drive the whole CLO API.
"""

from __future__ import annotations

import ast
import asyncio
import builtins
import contextlib
import inspect
import io
import json
import threading
import time
import traceback
from types import SimpleNamespace
from typing import Any, Callable

EXCLUDED = {"run_code", "get_code_api"}
SAFE_MODULES = {"json", "math", "re", "statistics", "itertools", "collections"}
MAX_OUTPUT = 20_000
DEFAULT_TIMEOUT = 300.0

_SAFE_BUILTINS = {
    name: getattr(builtins, name)
    for name in (
        "abs all any bool dict divmod enumerate filter float format frozenset int isinstance "
        "issubclass iter len list map max min next print range repr reversed round set slice "
        "sorted str sum tuple zip chr ord hash id bin hex oct pow callable "
        "Exception ValueError TypeError KeyError IndexError RuntimeError StopIteration "
        "ArithmeticError ZeroDivisionError AttributeError LookupError True False None"
    ).split()
}


class CodeModeError(Exception):
    """Raised inside a script for a refused construct or an exhausted deadline."""


def _tools(mcp) -> dict[str, Any]:
    return {t.name: t for t in mcp._tool_manager.list_tools() if t.name not in EXCLUDED}


# ─── The typed API ─────────────────────────────────────────────────────────


def _annotation(a: Any) -> str:
    if a is inspect.Parameter.empty:
        return "Any"
    if isinstance(a, str):
        return a
    return getattr(a, "__name__", None) or str(a).replace("typing.", "")


def _signature(tool) -> str:
    fn = tool.fn
    parts = []
    for p in inspect.signature(fn).parameters.values():
        text = f"{p.name}: {_annotation(p.annotation)}"
        if p.default is not inspect.Parameter.empty:
            text += f" = {p.default!r}"
        parts.append(text)
    ret = inspect.signature(fn).return_annotation
    return f"clo.{tool.name}({', '.join(parts)}) -> {_annotation(ret) if ret is not inspect.Signature.empty else 'dict'}"


def _summary(tool) -> str:
    doc = inspect.cleandoc(tool.description or "")
    return doc.split("\n\n")[0].replace("\n", " ").strip()


def api_listing(mcp, contains: str | None = None) -> dict:
    """The tools as Python signatures. Unfiltered: signature and one-line summary. Filtered: the
    full docstring of each match as well, which is where the argument meanings live."""
    needle = (contains or "").lower()
    tools = _tools(mcp)
    chosen = [t for n, t in sorted(tools.items()) if needle in n.lower() or (needle and needle in _summary(t).lower())]
    lines = []
    for t in chosen:
        lines.append(_signature(t))
        lines.append("    " + (_summary(t) if not needle else inspect.cleandoc(t.description or "").replace("\n", "\n    ")))
    return {
        "count": len(chosen),
        "total": len(tools),
        "usage": "Call as clo.<name>(...) inside run_code. Each returns what the matching tool returns.",
        "api": "\n".join(lines),
    }


# ─── The sandbox ───────────────────────────────────────────────────────────


def _guarded_import(name, globals=None, locals=None, fromlist=(), level=0):
    if level == 0 and name.split(".")[0] in SAFE_MODULES:
        return builtins.__import__(name, globals, locals, fromlist, level)
    raise CodeModeError(f"import {name!r} is not allowed; available: {', '.join(sorted(SAFE_MODULES))}")


def check_source(code: str) -> ast.AST:
    """Parse, and refuse the constructs that reach outside the sandbox."""
    tree = ast.parse(code, mode="exec")
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr.startswith("__"):
            raise CodeModeError(f"attribute {node.attr!r} is not allowed")
        if isinstance(node, ast.Name) and node.id.startswith("__"):
            raise CodeModeError(f"name {node.id!r} is not allowed")
    return tree


def _bind(tools: dict[str, Any], deadline: float, calls: list) -> SimpleNamespace:
    def make(tool) -> Callable:
        def call(*args, **kwargs):
            if time.monotonic() > deadline:
                raise CodeModeError("run_code timeout reached before this call; nothing further was sent to CLO")
            calls.append(tool.name)
            out = tool.fn(*args, **kwargs)
            if inspect.iscoroutine(out):
                out = asyncio.run(out)
            return out

        call.__name__ = tool.name
        return call

    return SimpleNamespace(**{name: make(t) for name, t in tools.items()})


def _jsonable(value: Any) -> Any:
    return json.loads(json.dumps(value, default=str))


def execute(mcp, code: str, timeout: float = DEFAULT_TIMEOUT) -> dict:
    """Run `code` with the tools bound as `clo`. Returns {ok, output, result, calls, error?}."""
    tools = _tools(mcp)
    calls: list[str] = []
    out = io.StringIO()
    outcome: dict[str, Any] = {}
    try:
        tree = check_source(code)
    except (SyntaxError, CodeModeError) as e:
        return {"ok": False, "output": "", "calls": 0, "error": f"{type(e).__name__}: {e}"}

    deadline = time.monotonic() + timeout
    env = {
        "__builtins__": {**_SAFE_BUILTINS, "__import__": _guarded_import},
        "clo": _bind(tools, deadline, calls),
        "result": None,
    }

    def work():
        try:
            with contextlib.redirect_stdout(out):
                exec(compile(tree, "<run_code>", "exec"), env)
            outcome["ok"] = True
        except BaseException as e:  # a script error is a result to report, never a server crash
            tb = traceback.extract_tb(e.__traceback__)
            line = next((f.lineno for f in reversed(tb) if f.filename == "<run_code>"), None)
            outcome["ok"] = False
            outcome["error"] = f"{type(e).__name__}: {e}" + (f" (line {line})" if line else "")

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    thread.join(timeout + 5)
    text = out.getvalue()
    if len(text) > MAX_OUTPUT:
        text = text[:MAX_OUTPUT] + f"\n... [{len(text) - MAX_OUTPUT} more characters cut; print less]"
    report: dict[str, Any] = {"ok": outcome.get("ok", False), "output": text, "calls": len(calls)}
    if thread.is_alive():
        report["error"] = "script did not finish (blocked inside a CLO call); CLO may still be working"
    elif not outcome.get("ok"):
        report["error"] = outcome.get("error", "unknown error")
    if report["ok"]:
        try:
            report["result"] = _jsonable(env.get("result"))
        except Exception as e:
            report["ok"] = False
            report["error"] = f"result is not serialisable: {e}"
    return report


def register(mcp) -> None:
    """Add get_code_api and run_code to `mcp`. Call after every other tool is registered."""

    @mcp.tool()
    def get_code_api(contains: str | None = None) -> dict:
        """List the CLO3D tools as a Python API for run_code: one signature per tool.

        Unfiltered, each tool gets its signature and a one-line summary. Pass `contains` (matches
        tool names and summaries, case-insensitive) to get the full documentation of just those
        tools, which is where the argument meanings are.

        Args:
            contains: Substring filter, e.g. "pattern" or "fabric".
        """
        return api_listing(mcp, contains)

    @mcp.tool()
    def run_code(code: str, timeout_seconds: float = DEFAULT_TIMEOUT) -> dict:
        """Run a Python script that drives CLO3D, instead of calling tools one at a time.

        Use this whenever a job takes more than two or three tool calls, or the next call needs a
        value from the previous one: loops over pieces, renaming, grading, fabric sweeps, batch
        exports. Intermediate results stay inside the script; only what it print()s and its final
        `result` variable come back, so print summaries, not whole dumps.

        Every tool is bound as clo.<tool_name>(...) with the same arguments and return value as the
        tool (see get_code_api). Example:

            pieces = clo.get_pattern_list()["patterns"]
            for p in pieces:
                clo.set_pattern_name(p["index"], "FRONT-" + p["name"])
            result = {"renamed": len(pieces)}

        Limits: json, math, re, statistics, itertools and collections can be imported; there is no
        file or network access (use the export and import tools for files). On error the output so
        far, the error and its line come back, and calls already made are NOT rolled back, so check
        state before re-running. Use dry-run options (apply_pattern_json dry_run=True) first for
        anything destructive.

        Args:
            code: Python source. Set `result` to return a value.
            timeout_seconds: No further clo call starts after this many seconds.
        """
        return execute(mcp, code, timeout_seconds)
