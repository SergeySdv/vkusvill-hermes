"""Read-only public discovery. Never accept or install remote schemas."""

import asyncio
import json
import re
from importlib.resources import files

from vv.mcp_provider import discover_public, structural_schema


def paths(old, new, path="$"):
    if isinstance(old, dict) and isinstance(new, dict):
        for key in sorted(old.keys() | new.keys()):
            field = key if re.fullmatch(r"[a-zA-Z0-9_$-]{1,80}", key) else "<field>"
            child = f"{path}.{field}"
            if key not in new or key not in old:
                yield child
            else:
                yield from paths(old[key], new[key], child)
    elif old != new:
        yield path


def compare(snapshot, tools):
    actual = {}
    for tool in tools:
        name = tool["name"]
        if name in actual or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", name):
            raise ValueError("Invalid discovery")
        if not isinstance(tool["inputSchema"], dict):
            raise ValueError("Missing schema")
        actual[name] = tool["inputSchema"]
    changed = {}
    for name in sorted(snapshot.keys() & actual.keys()):
        diff = list(paths(structural_schema(snapshot[name]), structural_schema(actual[name])))
        if diff:
            changed[name] = diff
    return {
        "count": len(actual),
        "added": sorted(actual.keys() - snapshot.keys()),
        "missing": sorted(snapshot.keys() - actual.keys()),
        "blocked": changed,
    }


def main():
    try:
        snapshot = json.loads(files("vv").joinpath("schemas.json").read_text())
        report = compare(snapshot, asyncio.run(asyncio.wait_for(discover_public(), 60)))
    except Exception as exc:
        print(json.dumps({"check_failed": type(exc).__name__}))
        return 2
    print(json.dumps(report, sort_keys=True))
    return int(any(report[key] for key in ("added", "missing", "blocked")))


if __name__ == "__main__":
    raise SystemExit(main())
