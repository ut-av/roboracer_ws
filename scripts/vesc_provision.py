#!/usr/bin/env python3
"""Host entrypoint forwarding to params/vesc/vesc_provision.py (mounted in containers)."""

import os
import sys
from pathlib import Path

TARGET = Path(__file__).resolve().parent.parent / "params" / "vesc" / "vesc_provision.py"
os.execv(sys.executable, [sys.executable, str(TARGET), *sys.argv[1:]])
