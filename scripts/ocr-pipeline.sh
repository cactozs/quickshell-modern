#!/usr/bin/env bash
# Region OCR pipeline entry point.  The implementation lives in
# ocr-pipeline.py so the candidate selection and TSV parsing are testable and
# don't depend on awk/gawk behaviour.
set -euo pipefail

root=$(cd "$(dirname "$0")" && pwd)
exec python3 "$root/ocr-pipeline.py" "$@"
