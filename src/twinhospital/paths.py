"""Locations in an editable TwinHospital checkout."""

from pathlib import Path

PACKAGE_DIR = Path(__file__).resolve().parent
CONFIG_DIR = PACKAGE_DIR / "config"
REPOSITORY_ROOT = PACKAGE_DIR.parents[1]
DEPLOY_DIR = REPOSITORY_ROOT / "deploy"
