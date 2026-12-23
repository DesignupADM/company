import argparse
import json
import sys
from pathlib import Path

from . import PublicGames, analyze
from .detector import BUDGET, SCOPES


def main():
    p = argparse.ArgumentParser(
        description="Inspect one previously captured public page locally"
    )
    p.add_argument("--html", type=Path)
    p.add_argument("--har", type=Path)
    p.add_argument("--page-ref")
    p.add_argument("--scope", choices=sorted(SCOPES), default="other")
    p.add_argument("--restricted", action="store_true")
    p.add_argument(
        "--public-games-entry",
        type=int,
        help="Opt-in. Zero-based index of ONE pre-reviewed public JSON catalogue GET",
    )
    p.add_argument("--list-path", default="games")
    p.add_argument("--supplier", default="provider")
    p.add_argument("--title", default="name")
    args = p.parse_args()
    if not args.html and not args.har and not args.restricted:
        p.error("Provide HTML or HAR")
    try:
        html = ""
        if args.html and not args.restricted:
            if args.html.stat().st_size > BUDGET:
                raise ValueError("Input too large")
            html = args.html.read_text(encoding="utf-8-sig")
        public = None
        if args.public_games_entry is not None:
            public = PublicGames(
                args.public_games_entry, args.list_path, args.supplier, args.title
            )
        result = analyze(
            html,
            args.har,
            scope=args.scope,
            page_ref=args.page_ref,
            restricted=args.restricted,
            public_games=public,
        )
    except Exception as error:  # noqa: BLE001 - CLI privacy boundary
        # Malformed HAR exceptions may include fragments of request data.
        print(
            "Capture rejected ("
            + type(error).__name__
            + "). Check file format, page selection, list mapping and size limits.",
            file=sys.stderr,
        )
        return 2
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
