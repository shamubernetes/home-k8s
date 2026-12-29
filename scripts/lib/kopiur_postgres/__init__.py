"""Standard-library-only PostgreSQL + PVC Kopiur drill modules."""
from __future__ import annotations

from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from .bundle import validate_tree_members, verify_bundle
from .drill import DRILL_LABEL_KEY, DRILL_LABEL_VALUE, DockerDrill, run
from .scenarios import fixture, restore_pvc
from .validators import (
    CAPTURE,
    CONTRACTS,
    PAIRED_APPS,
    PG_IMAGE,
    RADARR_IMAGE,
    RADARR_RECURRING,
    WHISPARR_CONSISTENCY,
    validate_bazarr_api,
    validate_radarr_api,
)

__all__ = [
    "CAPTURE",
    "CONTRACTS",
    "DRILL_LABEL_KEY",
    "DRILL_LABEL_VALUE",
    "DockerDrill",
    "PAIRED_APPS",
    "PG_IMAGE",
    "RADARR_IMAGE",
    "RADARR_RECURRING",
    "ROOT",
    "WHISPARR_CONSISTENCY",
    "fixture",
    "restore_pvc",
    "run",
    "validate_bazarr_api",
    "validate_radarr_api",
    "validate_tree_members",
    "verify_bundle",
]
