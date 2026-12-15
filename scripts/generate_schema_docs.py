#!/usr/bin/env python3
"""Generate human-readable Meltano schema docs with json-schema-for-humans (#7327).

The Meltano JSON schema is authoritative but hard to read as raw JSON. A
generated, browsable HTML doc makes it usable for contributors and for anyone
writing a meltano.yml by hand. This script wraps the generator so the doc can be
regenerated from CI or a local ``make`` target instead of drifting out of date.

Usage:
    python scripts/generate_schema_docs.py
    python scripts/generate_schema_docs.py --check
    python scripts/generate_schema_docs.py --schema path/to/schema.json --output docs/.../meltano.html
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

DEFAULT_SCHEMA = Path("src/meltano/core/bundle/schema/meltano.schema.json")
DEFAULT_OUTPUT = Path("docs/static/schema/meltano.html")
CLI = "generate-schema-doc"


def find_schema(explicit: str | None) -> Path | None:
    if explicit:
        p = Path(explicit)
        return p if p.is_file() else None
    if DEFAULT_SCHEMA.is_file():
        return DEFAULT_SCHEMA
    # Fall back to a unique filename match if the bundle layout moves.
    matches = (
        [p for p in Path("src").rglob("meltano.schema.json")]
        if Path("src").is_dir()
        else []
    )
    return matches[0] if len(matches) == 1 else None


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--schema", help="path to the JSON schema")
    p.add_argument("--output", help="path of the generated HTML")
    p.add_argument(
        "--check",
        action="store_true",
        help="report what would be generated, write nothing",
    )
    args = p.parse_args()

    schema = find_schema(args.schema)
    if schema is None:
        print(
            "[fail] could not locate meltano.schema.json; pass --schema",
            file=sys.stderr,
        )
        return 2
    output = Path(args.output) if args.output else DEFAULT_OUTPUT
    print(f"[info] schema={schema} -> {output}")

    if shutil.which(CLI) is None:
        print("[fail] json-schema-for-humans is not installed", file=sys.stderr)
        print("[hint] uv pip install json-schema-for-humans", file=sys.stderr)
        return 3
    if args.check:
        print("[ok] generator available; run without --check to write the doc")
        return 0

    output.parent.mkdir(parents=True, exist_ok=True)
    cmd = [CLI, "--config", "template_name=md", str(schema), str(output)]
    result = subprocess.run(cmd, check=False)
    if result.returncode != 0:
        print(f"[fail] generator exited with {result.returncode}", file=sys.stderr)
        return result.returncode
    print(f"[ok] wrote {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
