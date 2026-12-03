#!/usr/bin/env python3
"""Download and install taxuspt/garmin_mcp locally into development/garmin-mcp/ without editing requirements.txt."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

GARMIN_MCP_REPO_URL = "https://github.com/taxuspt/garmin_mcp.git"
DEFAULT_PINNED_REF = "main"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Install taxuspt/garmin_mcp into development/garmin-mcp/")
    parser.add_argument(
        "--target",
        default=str(Path(__file__).resolve().parent / "garmin-mcp"),
        help="Target virtual installation prefix (default: development/garmin-mcp)",
    )
    parser.add_argument(
        "--ref",
        default=os.getenv("GARMIN_MCP_REF", DEFAULT_PINNED_REF),
        help="Git branch/tag/commit reference of taxuspt/garmin_mcp",
    )
    args = parser.parse_args(argv)

    target_dir = Path(args.target).resolve()
    repo_root = Path(__file__).resolve().parent.parent.resolve()
    if not target_dir.is_relative_to(repo_root):
        raise ValueError(f"Target path {target_dir} must stay inside repository {repo_root}.")

    target_dir.mkdir(parents=True, exist_ok=True)
    spec = f"git+{GARMIN_MCP_REPO_URL}@{args.ref}"
    cmd = [sys.executable, "-m", "pip", "install", "--upgrade", "--target", str(target_dir), spec]
    print(f"Installing {spec} into {target_dir} ...")
    subprocess.check_call(cmd)
    print("garmin_mcp installation complete.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
