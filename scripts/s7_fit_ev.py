"""
scripts/s7_fit_ev.py — alias of scripts/ev_oos_eval.py (NET_EV_PATH_V1 has no
fitted parameter: "fitting" it is running its pre-registered §3.4 validation).
"""
from __future__ import annotations

import sys

from scripts.ev_oos_eval import main

if __name__ == "__main__":
    sys.exit(main())
