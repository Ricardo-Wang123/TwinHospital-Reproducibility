"""Build the OpenHIS diagnosis catalogue from the MIMIC diagnosis dictionary."""

from pathlib import Path
import sys

from twinhospital.tools.build_mimic_diagnosis_catalogue import build, main

if __name__ == "__main__":
    main()
