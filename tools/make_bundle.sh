#!/usr/bin/env bash
# Bundle the committed tree as a zip, then prove it installs and passes from scratch: unzip into an empty
# directory, create a fresh virtual environment, `pip install -e ".[test]"` from the package index (no cache),
# and run the whole test suite with that environment. Run it twice: with the newest versions the ranges in
# pyproject.toml allow, and with the oldest ones.
# Usage: bash tools/make_bundle.sh STAGE OUT_DIR [PYTHON]   (the working tree must be committed and clean)
set -euo pipefail
stage="$1"; out="$2"; py="${3:-python3.12}"
root="$(cd "$(dirname "$0")/.." && pwd)"
cd "$root"
[ -z "$(git status --porcelain)" ] || { echo "working tree not clean; commit first" >&2; exit 2; }
version="$(python3 -c 'import sys; sys.path.insert(0, "src"); import eae; print(eae.__version__)')"
commit="$(git rev-parse --short HEAD)"
name="excel-assurance-engine-stage${stage}-v${version}"
mkdir -p "$out"
zip="$out/${name}.zip"
git archive --format=zip --prefix="${name}/" -o "$zip" HEAD
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT
(cd "$work" && unzip -q "$zip")
cd "$work/$name"
# oldest versions the ranges allow (keep in step with pyproject.toml)
oldest=("defusedxml==0.7.1" "pytest==8.0.0" "hypothesis==6.100.0" "jsonschema==4.20.0" "openpyxl==3.1.0")
for mode in newest oldest; do
  "$py" -m venv "$work/venv-$mode"
  if [ "$mode" = newest ]; then
    "$work/venv-$mode/bin/pip" install --no-cache-dir -q -e ".[test]"
  else
    "$work/venv-$mode/bin/pip" install --no-cache-dir -q -e . "${oldest[@]}"
  fi
  "$work/venv-$mode/bin/eae" self-test >/dev/null
  "$work/venv-$mode/bin/python" -m pytest -q -p no:cacheprovider 2>&1 | tail -1 | tee "$work/result-$mode.txt"
  grep -q " passed" "$work/result-$mode.txt" && ! grep -qE "failed|error" "$work/result-$mode.txt" \
    || { echo "tests failed in bundle ($mode dependencies)" >&2; exit 1; }
  echo "  $mode: $("$work/venv-$mode/bin/pip" freeze | grep -iE '^(defusedxml|pytest|hypothesis|jsonschema|openpyxl)==' | tr '\n' ' ')"
done
count="$(unzip -Z1 "$zip" | grep -vc '/$')"
echo "bundle: $zip  commit $commit  files $count  python $("$py" --version)  sha256 $(sha256sum "$zip" | cut -d' ' -f1)"
