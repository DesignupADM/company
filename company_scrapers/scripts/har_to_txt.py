"""Convert HAR files into text request summaries saved beside each HAR.

Usage:
    python scripts/har_to_txt.py                      # converts all .har in har_captures/
    python scripts/har_to_txt.py har_captures/network_promofy.ai.har
    python scripts/har_to_txt.py har_captures/other_dir
"""

import argparse
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from company_scrapers.network_har import har_to_txt  # noqa: E402


def main():
    parser = argparse.ArgumentParser(description="Convert HAR files to .txt request summaries")
    parser.add_argument("paths", nargs="*", help="HAR files or directories (default: har_captures/)")
    args = parser.parse_args()

    paths = args.paths or [os.path.join(ROOT, "har_captures")]
    har_files = []
    for p in paths:
        if os.path.isdir(p):
            for name in sorted(os.listdir(p)):
                if name.endswith(".har"):
                    har_files.append(os.path.join(p, name))
        elif os.path.isfile(p):
            har_files.append(p)

    if not har_files:
        print("No .har files found.")
        return 1

    for har_path in har_files:
        try:
            txt_path = har_to_txt(har_path)
            print(f"{har_path} -> {txt_path}")
        except Exception as e:
            print(f"Failed to convert {har_path}: {e}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
