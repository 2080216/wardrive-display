#!/usr/bin/env bash
# Desktop drop / "Open With" wrapper around wigle-split.py.
# Receives the selected .wiglecsv files as arguments (KDE passes %F), combines
# them into 25 MB sections, and writes them to a timestamped folder beside the
# first file. Run from a terminal that stays open so you can read the result.
set -euo pipefail
HERE="$(dirname "$(readlink -f "$0")")"

if [ "$#" -eq 0 ]; then
  echo "No files selected."
  echo
  echo "To COMBINE several WigleCSV files into one:"
  echo "  select them all together, then Open With -> 'Wigle Combine + Split'"
  echo "  (or drop the whole selection onto the icon)."
  echo
  read -rp "Press Enter to close."
  exit 1
fi

first="$1"
dir="$(dirname "$(readlink -f "$first")")"
out="$dir/wigle-sections-$(date +%Y%m%d-%H%M%S)"

echo "==================================================================="
echo " Combining $# selected WigleCSV file(s) into one dataset,"
echo " then splitting at 25 MB (WiGLE's per-file upload cap)."
echo " One file in = one combined file out (unless it is over 25 MB)."
echo "==================================================================="
echo
python3 "$HERE/wigle-split.py" --out "$out" "$@"
echo
echo "-------------------------------------------------------------------"
echo " Done. Combined file(s) ready to upload are in:"
echo "   $out"
echo "-------------------------------------------------------------------"
echo
read -rp "Press Enter to close."
