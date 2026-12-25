#!/usr/bin/env python3
"""Small mode/protocol helpers used by the skill and local tests."""

from __future__ import annotations

import argparse
import json
import re
from typing import Any

MODES = ("dry-run", "assisted", "autonomous")
MODE_RE = re.compile(r"(?i)(?:^|[\s&])mode[=:](dry-run|assisted|autonomous)(?:$|[\s])")


def parse_directive(text: str) -> dict[str, Any]:
    hit = MODE_RE.search(text or "")
    return {"mode": hit.group(1).lower() if hit else None}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("text", nargs="*", default=[])
    args = parser.parse_args()
    print(json.dumps(parse_directive(" ".join(args.text)), sort_keys=True))


if __name__ == "__main__":
    main()
