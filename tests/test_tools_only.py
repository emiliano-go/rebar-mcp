"""The tools-only contract: this repo declares tools, it runs none.

The rules layer (validation, routing vocabulary) lives in the main rebar
repository; this repository declares and implements the tools and serves
them over MCP. What must hold here is that the registry on disk is complete
and MCP-describable on its own: every tool has a name, a description, at
least one action and typed fields, and the manifest generator yields one
MCP tool per registry entry with the declared actions as its enum.
"""
import importlib.util
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
spec = importlib.util.spec_from_file_location(
    "rebar_tools", os.path.join(ROOT, "rebar_mcp_server", "declarations.py"))
tools_mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tools_mod)

fails = 0


def gate(name, cond, note=""):
    global fails
    print("%s %s %s" % ("PASS" if cond else "FAIL", name, str(note)[:140]))
    if not cond:
        fails += 1


reg = tools_mod.load_registry()
entries = reg["tools"]
gate("the registry declares tools", len(entries) >= 16, len(entries))
gate("every entry names itself, describes itself, and acts",
     all(t.get("name") and t.get("description") and t.get("actions")
         for t in entries))
gate("every entry declares typed fields",
     all(t.get("fields") for t in entries))
gate("tool names are unique",
     len({t["name"] for t in entries}) == len(entries))

manifest = tools_mod.mcp_tools()
gate("the MCP manifest has one tool per registry entry",
     len(manifest) == len(entries), len(manifest))
gate("every manifest tool is MCP-shaped",
     all(m.get("name") and m.get("description")
         and m["inputSchema"]["type"] == "object"
         and "action" in m["inputSchema"]["properties"]
         for m in manifest))
gate("each manifest action enum is exactly the declared actions",
     all(set(m["inputSchema"]["properties"]["action"]["enum"])
         == set(t["actions"])
         for m, t in zip(manifest, entries)))
gate("declared fields become typed properties",
     all(set(t["fields"]) <= set(m["inputSchema"]["properties"])
         for m, t in zip(manifest, entries)))

print("TOOLS-ONLY-DONE fails=%d" % fails)
sys.exit(0 if fails == 0 else 1)
