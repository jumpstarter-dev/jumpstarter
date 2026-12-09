#!/usr/bin/env python3
"""Run the workspace driver-telemetry check (JEP-0013 Phase 4)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import driver_telemetry_check

raise SystemExit(driver_telemetry_check.main())
