"""Invoke MZ SDK commands with an explicitly selected current Core."""
import argparse
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from mz_operation import bootstrap


def main():
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--core-src", type=Path, required=True)
    args, remaining = parser.parse_known_args()
    bootstrap(args.core_src)
    from game_l10n.mz_cli import main as sdk_main
    return sdk_main(remaining)


if __name__ == "__main__":
    raise SystemExit(main())
