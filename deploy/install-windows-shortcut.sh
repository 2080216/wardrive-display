#!/usr/bin/env bash
# WSL2: put a "Wardrive" icon on the Windows desktop. Double-clicking it opens
# Windows Terminal, starts this WSL distro, attaches bound USB WiFi adapters
# (bin/wsl-usb-attach.sh), and runs the normal launcher (bin/start-wardrive.sh):
# display server + dashboard in your Windows browser + Kismet.
#
# Run once from inside WSL:   deploy/install-windows-shortcut.sh
# Remove: delete Wardrive.lnk from the Windows desktop.
set -eu

grep -qi microsoft /proc/version 2>/dev/null || { echo "Not running under WSL." >&2; exit 1; }

PROJECT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DISTRO="${WSL_DISTRO_NAME:?WSL_DISTRO_NAME not set}"
LAUNCH="$PROJECT/bin/start-wardrive.sh"

cd /mnt/c   # keep Windows tools off a \\wsl$ cwd

# Prefer Windows Terminal; fall back to the classic console via wsl.exe.
if powershell.exe -NoProfile -Command "if (Get-Command wt.exe -ErrorAction SilentlyContinue) {exit 0} else {exit 1}" >/dev/null 2>&1; then
  TARGET='%LOCALAPPDATA%\Microsoft\WindowsApps\wt.exe'
  ARGS="--title Wardrive wsl.exe -d $DISTRO -- bash -lc '$LAUNCH || true && read -rp \"Wardrive stopped. Press Enter to close.\"'"
else
  TARGET='%SystemRoot%\System32\wsl.exe'
  ARGS="-d $DISTRO -- bash -lc '$LAUNCH || true && read -rp \"Wardrive stopped. Press Enter to close.\"'"
fi

# Pass the values through the environment so no quoting survives into PowerShell.
WR_TARGET="$TARGET" WR_ARGS="$ARGS" WSLENV="WR_TARGET:WR_ARGS" powershell.exe -NoProfile -Command '
  $desk = [Environment]::GetFolderPath("Desktop")
  $lnk  = Join-Path $desk "Wardrive.lnk"
  $sh   = New-Object -ComObject WScript.Shell
  $s    = $sh.CreateShortcut($lnk)
  $s.TargetPath       = [Environment]::ExpandEnvironmentVariables($env:WR_TARGET)
  $s.Arguments        = $env:WR_ARGS
  $s.WorkingDirectory = $env:USERPROFILE
  $s.IconLocation     = "%SystemRoot%\System32\imageres.dll,170"
  $s.Description      = "Kismet wardrive: attach USB WiFi to WSL, start Kismet + dashboard"
  $s.Save()
  Write-Output "Created $lnk"
'
