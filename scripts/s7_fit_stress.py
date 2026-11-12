"""
scripts/s7_fit_stress.py — alias of scripts/stress_oos_eval.py (the name the
pre-registration §5 uses).  Fit + purged walk-forward OOS + calibration
metrics for STRESS_TRANSITION_3S_V1; --register appends the registry row.

    python -m scripts.s7_fit_stress --db <sqlite> [--json out.json] [--register] [--predict 2026-11-12T15:00]
"""
from __future__ import annotations

import sys

from scripts.stress_oos_eval import main

if __name__ == "__main__":
    sys.exit(main())
