#!/bin/bash -l
# Entry point for the Windows desktop icon (deploy/install-windows-shortcut.sh).
# Kept as a script so the shortcut passes no quoted arguments: Windows' command
# line parsing doesn't understand bash quoting and mangles them.
"$(dirname "$(readlink -f "$0")")/start-wardrive.sh"
echo
read -rp "Wardrive stopped. Press Enter to close."
