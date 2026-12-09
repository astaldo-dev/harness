#!/usr/bin/env python3
"""Writes the plugin of the roles for each agent the harness supports (agents/<agent>/) from roles/ and VERSION:
Panesmith adds it to the agents the user connected, with each agent's own command, from the paths in `agents` of
panesmith-harness.json. `python3 dev/agents.py --check` fails when a file is old."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from harness import agents  # noqa: E402


def version():
    return (ROOT / "VERSION").read_text(encoding="utf-8").strip()


def written(target):
    return {str(path.relative_to(target)): path.read_text(encoding="utf-8")
            for path in sorted(target.rglob("*")) if path.is_file()} if target.is_dir() else {}


def main(argv):
    old = []
    for name, adapter in agents.ADAPTERS.items():
        target = ROOT / "agents" / name
        if argv[1:] == ["--check"]:
            if written(target) != adapter.plugin_files(version()):
                old.append(name)
        else:
            adapter.write_files(target, version())
    if old:
        print(f"agents/{', agents/'.join(old)} old: run python3 dev/agents.py", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
