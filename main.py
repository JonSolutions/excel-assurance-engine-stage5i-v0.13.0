"""Application entry point: `python main.py audit model.xlsx` is equivalent to `eae audit model.xlsx`."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from eae.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
