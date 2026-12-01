"""loom-m4-acceptance: M4's acceptance driver (docs/phase1-m4-spec.md §7).

A placeholder for the console script `loom-m4-acceptance` (services/devstack/pyproject.toml),
which `loom-deploy acceptance --driver m4` runs in the `acceptance` container. The driver
itself replaces this module; until then it refuses every command (exit 2) and runs nothing.
"""

from __future__ import annotations

import sys
from collections.abc import Sequence


def main(argv: Sequence[str] | None = None) -> int:
    del argv
    print("loom-m4-acceptance: not built yet (docs/phase1-m4-spec.md §7)", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
