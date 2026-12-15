#!/usr/bin/env python3
"""Writes the backend of each app (apps/<app>/backend.py) from its modules: Panesmith installs one file as an app's
backend, so the modules go into it as texts, each loaded as a module of its own. A backend that starts roles
(`harness.agents`) gets the roles too (roles/*.md), as texts: it runs as a copy, with no `roles/` beside it.
`python3 dev/bundle.py --check` fails when a file is old."""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# The modules of each app's backend, `package.module`, in the order they load; the last one has `main(argv, script)`.
APPS = {
    "cockpit": ("harness.store", "harness.sessions", "harness.agents", "cockpit.files", "cockpit.git", "cockpit.main"),
    "panel": ("harness.store", "harness.sessions", "harness.agents", "harness.background", "harness.tasks", "panel.main"),
    "notes": ("harness.store", "harness.sessions", "notes.main"),
}

HEAD = '''#!/usr/bin/env python3
"""The backend of the {app} window of the Panesmith harness.

Written by dev/bundle.py from {sources}; change it there. Each module below is loaded as a module of its own."""

import sys
import types

SOURCES = {{}}
ROLES = {{}}
'''

TAIL = '''

def load():
    for name, source in SOURCES.items():
        package_name, _, module_name = name.partition(".")
        package = sys.modules.get(package_name)
        if package is None:
            package = types.ModuleType(package_name)
            package.__path__ = []
            sys.modules[package_name] = package
        module = types.ModuleType(name)
        module.__file__ = __file__
        module.__package__ = package_name
        sys.modules[name] = module
        setattr(package, module_name, module)
        exec(compile(source, name.replace(".", "/") + ".py", "exec"), module.__dict__)
        if name == "harness.agents":
            module.ROLE_TEXTS.update(ROLES)


if __name__ == "__main__":
    load()
    sys.exit(sys.modules[{main!r}].main(sys.argv, __file__))
'''


def source_of(name):
    """The file of module `package.module`: `harness/` at the root, the apps' packages in `src/`."""
    package, _, module = name.partition(".")
    base = ROOT if package == "harness" else ROOT / "src"
    return base / package / f"{module}.py"


def bundle(app):
    modules = APPS[app]
    packages = sorted({name.partition(".")[0] for name in modules})
    parts = [HEAD.format(app=app, sources=", ".join("harness/" if p == "harness" else f"src/{p}" for p in packages))]
    for name in modules:
        source = source_of(name).read_text(encoding="utf-8")
        if "'''" in source or source.endswith("\\\\"):
            raise SystemExit(f"{name} cannot go into a raw string: it has ''' or ends with a backslash")
        parts.append(f"\nSOURCES[{name!r}] = r'''{source}'''\n")
    if "harness.agents" in modules:
        for role in sorted((ROOT / "roles").glob("*.md")):
            parts.append(f"\nROLES[{role.stem!r}] = {role.read_text(encoding='utf-8')!r}\n")
    parts.append(TAIL.format(main=modules[-1]))
    return "".join(parts)


def target(app):
    return ROOT / "apps" / app / "backend.py"


def main(argv):
    apps = [app for app in APPS if source_of(APPS[app][-1]).exists()]
    if argv[1:] == ["--check"]:
        old = [app for app in apps if not target(app).exists() or target(app).read_text(encoding="utf-8") != bundle(app)]
        for app in old:
            print(f"{target(app).relative_to(ROOT)} is old: run python3 dev/bundle.py", file=sys.stderr)
        return 1 if old else 0
    for app in apps:
        target(app).write_text(bundle(app), encoding="utf-8")
        target(app).chmod(0o755)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
