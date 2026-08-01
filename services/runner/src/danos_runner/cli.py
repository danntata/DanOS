"""`danos <verb>` - the operator's terminal entry point.

One dispatcher rather than a script per verb, so `danos` with no arguments can
list what exists. An operator who cannot remember the command they need is the
normal case, not the exceptional one.
"""

from __future__ import annotations

import sys

VERBS = {
    "trace": ("danos_runner.trace_cli", "print every event sharing one trace id"),
}


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv

    if not args or args[0] in {"-h", "--help", "help"}:
        print("danos <verb> [args]\n")
        for verb, (_, help_text) in sorted(VERBS.items()):
            print(f"  {verb:<8} {help_text}")
        print()
        return 0 if args else 2

    verb, rest = args[0], args[1:]
    if verb not in VERBS:
        print(f"unknown verb {verb!r}; try one of: {', '.join(sorted(VERBS))}", file=sys.stderr)
        return 2

    module_name, _ = VERBS[verb]
    from importlib import import_module

    module = import_module(module_name)
    return int(module.main(rest))


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
