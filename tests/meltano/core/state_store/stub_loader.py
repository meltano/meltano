"""A loader with the `state` capability that keeps states in a JSON file."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def main() -> None:
    """Run the loader."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--state-namespace")
    parser.add_argument("--state-id")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--read-state", action="store_true")
    mode.add_argument("--write-state", type=Path)
    args = parser.parse_args()

    config = json.loads(args.config.read_text())
    if "state_path" not in config:
        sys.exit("Missing setting 'state_path'")
    store_path = Path(config["state_path"])
    store = json.loads(store_path.read_text()) if store_path.exists() else {}

    if args.read_state:
        print(json.dumps(store))  # noqa: T201
        return

    if args.write_state:
        for state_id, state in json.loads(args.write_state.read_text()).items():
            if state:
                store[state_id] = state
            else:
                store.pop(state_id, None)
        store_path.write_text(json.dumps(store))
        return

    last_state = None
    for line in sys.stdin:
        message = json.loads(line)
        if message["type"] == "STATE":
            print(json.dumps(message["value"]), flush=True)  # noqa: T201
            last_state = message["value"] or last_state
    if args.state_id and last_state:
        store[args.state_id] = last_state
        store_path.write_text(json.dumps(store))


if __name__ == "__main__":
    main()
