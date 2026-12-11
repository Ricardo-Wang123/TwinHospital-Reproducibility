"""Extract outpatient case inputs from a local MIMIC archive."""

from pathlib import Path
import sys

from twinhospital.handoff.mimic import main

if __name__ == "__main__":
    main()
