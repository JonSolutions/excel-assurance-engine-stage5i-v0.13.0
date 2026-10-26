"""Write a very large synthetic TEST FILE workbook to disk (streamed; never held in memory).

    python tools/make_large_workbook.py out.xlsx --rows 1000000 --cols 10 --formula-rows 20000
    eae audit out.xlsx --verbose            # shows the memory limit chosen and the peak per stage

1,000,000 x 10 gives about 334 MB of sheet XML (45 MB compressed).
"""
import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from eae.testing.huge_workbook import write_huge  # noqa: E402

ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
ap.add_argument("out")
ap.add_argument("--rows", type=int, default=1_000_000)
ap.add_argument("--cols", type=int, default=10)
ap.add_argument("--formula-rows", type=int, default=20_000)
a = ap.parse_args()
t0 = time.monotonic()
info = write_huge(a.out, a.rows, a.cols, a.formula_rows)
size = Path(a.out).stat().st_size
print(f"{a.out}: {size:,} bytes on disk, {info['xml_bytes']:,} bytes unzipped, {info['cells']:,} cells, "
      f"{info['formulas']:,} formulas ({time.monotonic() - t0:.0f} s)")
