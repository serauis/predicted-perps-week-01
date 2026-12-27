"""Sandbox entrypoint for predicted-perps-week-01.

The make.fun grader runs this file offline (``python3 -P -s main.py``).
Its only job is to copy the committed bind receipt ``PREDICTED.json``
from the repository mount (``/bot``) to ``/output/PREDICTED.json``
byte-for-byte.  Live trading happens outside the sandbox in ``bot.py``;
nothing here touches the network or any secret.
"""

from __future__ import annotations

import os
import shutil
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))


def _source_path() -> str:
    """Locate the committed receipt.

    The grader mounts the repository at ``/bot``; the environment
    override exists so the copy can be exercised locally, and the
    beside-this-file fallback covers running from a plain checkout.
    Whichever path wins, the bytes are copied unchanged — the scorer
    verifies the signed receipt inside, so reformatting the JSON here
    would be both pointless and risky.
    """
    bot_dir = os.environ.get("MAKEFUN_BOT_DIR", "").strip()
    if bot_dir:
        return os.path.join(bot_dir, "PREDICTED.json")
    mounted = os.path.join("/bot", "PREDICTED.json")
    if os.path.exists(mounted):
        return mounted
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(here, "PREDICTED.json")


def main() -> int:
    src = _source_path()
    out_dir = os.environ.get("MAKEFUN_OUTPUT_DIR", "").strip() or "/output"
    dst = os.path.join(out_dir, "PREDICTED.json")
    try:
        os.makedirs(out_dir, exist_ok=True)
        shutil.copyfile(src, dst)
    except OSError as exc:
        print(f"could not copy {src} to {dst}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
