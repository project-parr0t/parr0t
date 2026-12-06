"""Standalone RPG Maker MZ 1.8.0 unpack/pack entry point."""

import argparse
from pathlib import Path
from .adapter import pack, unpack


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m game_l10n.rpg_maker_mz")
    parser.add_argument("action", choices=("unpack", "pack"))
    parser.add_argument("input", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--workspace", type=Path, default=None)
    args = parser.parse_args(argv)
    func = unpack if args.action == "unpack" else pack
    func(args.input, args.output, workspace=args.workspace)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
