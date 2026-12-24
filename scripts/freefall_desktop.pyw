"""What the Freefall icon on the desktop starts (with pythonw, so no terminal)."""

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from freefall_go import use_harness_key  # noqa: E402

from freefall.desktop import main  # noqa: E402

os.chdir(Path.home())
sys.exit(main(ROOT / "runs" / "desktop.log", use_harness_key))
