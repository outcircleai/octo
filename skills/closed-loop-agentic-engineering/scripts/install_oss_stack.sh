#!/usr/bin/env bash
# Check or install the 0-EUR open-source Closed-Loop Agentic Engineering stack on Debian/Ubuntu Linux:
#   FreeCAD, Gmsh, CalculiX (ccx), Blender, headless Chrome/Chromium, and Python scientific deps.
#
# Usage:
#   ./install_oss_stack.sh --check     # Non-destructive readiness check (default)
#   ./install_oss_stack.sh --install   # Install missing apt/pip packages
set -euo pipefail

MODE="${1:---check}"

check_cmd() {
  local label="$1"
  shift
  for c in "$@"; do
    if command -v "$c" >/dev/null 2>&1; then
      printf "  [OK]   %-14s -> %s\n" "$label" "$(command -v "$c")"
      return 0
    fi
  done
  printf "  [MISS] %-14s -> not found (%s)\n" "$label" "$*"
  return 1
}

run_check() {
  local missing=0
  echo "=== Closed-Loop Agentic Engineering OSS Stack Check ==="
  check_cmd "FreeCAD" freecadcmd freecad FreeCADCmd || missing=$((missing + 1))
  check_cmd "Gmsh" gmsh || missing=$((missing + 1))
  check_cmd "CalculiX" ccx || missing=$((missing + 1))
  check_cmd "Blender" blender || missing=$((missing + 1))
  check_cmd "Chrome" google-chrome chromium chromium-browser || missing=$((missing + 1))
  check_cmd "Python3" python3 || missing=$((missing + 1))

  if python3 -c "import numpy, scipy" >/dev/null 2>&1; then
    printf "  [OK]   %-14s -> numpy + scipy importable\n" "Python-Sci"
  else
    printf "  [MISS] %-14s -> install numpy scipy\n" "Python-Sci"
    missing=$((missing + 1))
  fi

  echo "-------------------------------------------------------"
  if [ "$missing" -eq 0 ]; then
    echo "READY: All OSS engineering tools are available."
    return 0
  else
    echo "INCOMPLETE: $missing component(s) missing. Run with --install or install manually."
    return 1
  fi
}

case "$MODE" in
  --check)
    run_check
    ;;
  --install)
    if ! command -v apt-get >/dev/null 2>&1; then
      echo "ERROR: --install currently supports Debian/Ubuntu (apt-get). Install tools manually on this OS." >&2
      exit 2
    fi
    echo "Installing OSS engineering stack via apt-get (requires sudo)..."
    sudo apt-get update
    sudo apt-get install -y --no-install-recommends \
      freecad gmsh calculix-ccx blender python3-numpy python3-scipy
    echo "Note: For headless WebGL audits, ensure google-chrome or chromium is installed."
    run_check
    ;;
  -h|--help)
    echo "Usage: $0 [--check | --install]"
    exit 0
    ;;
  *)
    echo "Unknown option: $MODE (use --check or --install)" >&2
    exit 2
    ;;
esac
