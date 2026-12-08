"""Check that every workflow file is valid YAML and has no duplicate key.

Dec 8 2026: a second `BESTBUY_API_KEY` in monitor.yml's env block made the file unparseable. GitHub's answer is a failed run with no jobs, and
its cron is never registered at all - so no scheduled run had ever been created for this repository, and the watcher chain could not hand over
either. A plain `yaml.safe_load` does not complain about a duplicate key (it keeps the last one), so this walks the mapping nodes itself.
"""
from __future__ import annotations

import sys
from pathlib import Path

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"


def duplicate_keys(path):
    """[(line, key)] for every mapping key that appears twice in the file (nested mappings included)."""
    import yaml

    class Strict(yaml.SafeLoader):
        pass

    found = []

    def mapping(loader, node, deep=False):
        seen = set()
        values = {}
        for key_node, value_node in node.value:
            key = loader.construct_object(key_node, deep=deep)
            if key in seen:
                found.append((key_node.start_mark.line + 1, key))
            seen.add(key)
            values[key] = loader.construct_object(value_node, deep=deep)
        return values

    Strict.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, mapping)
    yaml.load(path.read_text(encoding="utf-8"), Loader=Strict)
    return found


def main():
    try:
        import yaml  # noqa: F401
    except ImportError:
        print("PyYAML is not installed, so the workflow files cannot be checked (pip install -r requirements.txt)")
        return 1
    bad = 0
    for path in sorted(WORKFLOWS.glob("*.yml")):
        try:
            for line, key in duplicate_keys(path):
                print(f"{path.name}:{line}: duplicate key {key!r}: GitHub rejects the whole workflow and never registers its cron")
                bad += 1
        except Exception as exc:  # noqa: BLE001 - an unparseable file is exactly what this exists to catch
            print(f"{path.name}: not valid YAML ({type(exc).__name__}: {exc})")
            bad += 1
    if bad:
        return 1
    print(f"workflows: {len(list(WORKFLOWS.glob('*.yml')))} files are valid YAML with no duplicate key")
    return 0


if __name__ == "__main__":
    sys.exit(main())
