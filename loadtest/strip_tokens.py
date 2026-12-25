"""Remove the login tokens that k6 writes into a summary export, so that it can be committed.

Usage: ``python loadtest/strip_tokens.py docs/proof/k6-before.json``
"""

import json
import sys
from pathlib import Path

for name in sys.argv[1:]:
    path = Path(name)
    summary = json.loads(path.read_text())
    summary.pop("setup_data", None)
    path.write_text(json.dumps(summary, indent=4) + "\n")
