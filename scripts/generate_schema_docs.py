# ruff: noqa: INP001
"""Generate human-readable Meltano schema docs with json-schema-for-humans (#7327).

The Meltano JSON schema is authoritative but hard to read as raw JSON. A
generated, browsable HTML doc makes it usable for contributors and for anyone
writing a meltano.yml by hand. This script wraps the generator so the doc can be
regenerated from the docs build or a local ``make`` target instead of drifting
out of date.

The generator is invoked through its Python API rather than a subprocess: the
schema/output paths are user-supplied, and building a shell command from them
would put untrusted path strings into a subprocess argument list. Using the
library also makes ``--check`` able to render and compare without side effects.

Usage:
    python scripts/generate_schema_docs.py
    python scripts/generate_schema_docs.py --check
    python scripts/generate_schema_docs.py --schema schema.json
    python scripts/generate_schema_docs.py --output schema_doc.html
"""

from __future__ import annotations

import argparse
import dataclasses
import filecmp
import shutil
import sys
import tempfile
from importlib import metadata
from pathlib import Path

DEFAULT_SCHEMA = Path("src/meltano/core/bundle/schema/meltano.schema.json")
DEFAULT_OUTPUT = Path("docs/static/schema/schema_doc.html")
GENERATOR_PACKAGE = "json-schema-for-humans"
# Exact pin requested by #7327; bump deliberately when regenerating.
GENERATOR_VERSION_PIN = "1.2.0"
HTML_NAME = "schema_doc.html"
ASSET_NAMES = ("schema_doc.min.js", "schema_doc.css")


def find_schema(explicit: str | None) -> Path | None:
    """Resolve the schema path from an explicit value or the bundle layout."""
    if explicit:
        p = Path(explicit)
        return p if p.is_file() else None
    if DEFAULT_SCHEMA.is_file():
        return DEFAULT_SCHEMA
    # Fall back to a unique filename match if the bundle layout moves.
    matches = (
        list(Path("src").rglob("meltano.schema.json")) if Path("src").is_dir() else []
    )
    return matches[0] if len(matches) == 1 else None


def load_generator() -> tuple[object, object]:
    """Return (generate_from_filename, config_factory) or (None, None)."""
    try:
        from json_schema_for_humans.generate import generate_from_filename
        from json_schema_for_humans.generation_configuration import (
            GenerationConfiguration,
        )
    except ImportError:
        return None, None
    return generate_from_filename, GenerationConfiguration


def make_config(config_cls: type[object]) -> object:
    """Build the HTML config with the flags #7327 asks for.

    Filtering by dataclass fields keeps this working across generator releases
    that add or rename configuration options.
    """
    wanted = {
        "template_name": "html",  # HTML template for an .html destination
        "expand_buttons": True,  # --expand-buttons
        "minify": True,  # --minify
        "copy_css": True,
        "copy_js": True,
        "show_toc": True,
    }
    fields = {f.name for f in dataclasses.fields(config_cls)}
    return config_cls(**{k: v for k, v in wanted.items() if k in fields})


def installed_version() -> str | None:
    """Return the installed generator version, or None when it is missing."""
    try:
        return metadata.version(GENERATOR_PACKAGE)
    except metadata.PackageNotFoundError:
        return None


def render(schema: Path, dest: Path) -> Path:
    """Render schema into dest (a temporary directory) and return the HTML path."""
    generate, config_cls = load_generator()
    if generate is None:
        msg = (
            f"{GENERATOR_PACKAGE} is not installed; install the pinned version "
            f"with: uv pip install {GENERATOR_PACKAGE}=={GENERATOR_VERSION_PIN}"
        )
        raise RuntimeError(msg)
    dest.mkdir(parents=True, exist_ok=True)
    html = dest / HTML_NAME
    generate(str(schema), str(html), config=make_config(config_cls))
    if not html.is_file():
        msg = "generator completed without producing schema_doc.html"
        raise RuntimeError(msg)
    return html


def compare(rendered_dir: Path, output: Path) -> list[str]:
    """Report missing or stale targets; an empty list means docs are up to date."""
    problems = []
    pairs = [(rendered_dir / HTML_NAME, output)]
    pairs += [(rendered_dir / n, output.parent / n) for n in ASSET_NAMES]
    for src, dst in pairs:
        if not dst.is_file():
            problems.append(f"missing {dst}")
        elif not src.is_file():
            problems.append(f"generator did not produce {src.name}")
        elif not filecmp.cmp(src, dst, shallow=False):
            problems.append(f"stale {dst}")
    return problems


def publish(rendered_dir: Path, output: Path) -> list[str]:
    """Atomically replace each target and copy the generator's JS/CSS assets."""
    output.parent.mkdir(parents=True, exist_ok=True)
    written = []
    for name in (HTML_NAME, *ASSET_NAMES):
        src = rendered_dir / name
        if not src.is_file():
            continue
        dst = output.parent / (HTML_NAME if name == HTML_NAME else name)
        # Render into a temp file next to the destination, then os.replace:
        # an interrupted generation cannot leave a half-written doc behind.
        tmp = dst.with_name(dst.name + ".tmp")
        shutil.copyfile(src, tmp)
        tmp.replace(dst)
        written.append(str(dst))
    return written


def main() -> int:
    """Run the schema docs generator CLI and return a process exit code."""
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--schema", help="path to the JSON schema")
    p.add_argument("--output", help="path of the generated HTML")
    p.add_argument(
        "--check",
        action="store_true",
        help="render into a temp dir and fail if checked-in docs are missing or stale",
    )
    args = p.parse_args()

    schema = find_schema(args.schema)
    if schema is None:
        sys.stderr.write("[fail] could not locate meltano.schema.json; pass --schema\n")
        return 2
    output = Path(args.output) if args.output else DEFAULT_OUTPUT
    sys.stdout.write(f"[info] schema={schema} -> {output}\n")

    version = installed_version()
    if version is None:
        sys.stderr.write(f"[fail] {GENERATOR_PACKAGE} is not installed\n")
        sys.stderr.write(
            f"[hint] uv pip install {GENERATOR_PACKAGE}=={GENERATOR_VERSION_PIN}\n"
        )
        return 3
    if version != GENERATOR_VERSION_PIN:
        sys.stderr.write(
            f"[warn] generator {version} != pinned {GENERATOR_VERSION_PIN}; "
            "output may differ across environments\n"
        )

    try:
        with tempfile.TemporaryDirectory(prefix="meltano-schema-docs-") as tmp:
            rendered = render(schema, Path(tmp))
            if args.check:
                problems = compare(rendered.parent, output)
                if problems:
                    for x in problems:
                        sys.stderr.write(f"[fail] {x}\n")
                    sys.stderr.write("[hint] run without --check to regenerate\n")
                    return 1
                sys.stdout.write(f"[ok] {output} and its assets are up to date\n")
                return 0
            written = publish(rendered.parent, output)
    except (RuntimeError, OSError, ValueError) as exc:
        sys.stderr.write(f"[fail] generation failed: {exc}\n")
        return 4

    for f in written:
        sys.stdout.write(f"[ok] wrote {f}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
