#!/usr/bin/env bash
# Linux/Codespaces bootstrap. Never force-reset a checkout or push to GitHub.
set -Eeuo pipefail

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
cd "$ROOT"
SCOPE=all
INSTALL_SYSTEM=0
RESOLVE=0
FETCH_ONLY=0
JOBS=2

usage() {
    cat <<'USAGE'
Usage: bash scripts/setup_tools.sh [options]
  --scope python|ramulator|xyce|electrical|all   (default: all)
  --install-system-deps   Install host Linux prerequisites with apt (may use sudo). Docker is checked separately.
  --resolve               Resolve missing source commits and update tools.lock.yaml.
  --fetch-only            Fetch source and record commits; skip native builds/tests.
                          For electrical scope, fetch/inventory only the hybrid repo.
  --jobs N                Ramulator build parallelism (default: 2).
  --help                  Show this message.
USAGE
}

while (($#)); do
    case "$1" in
        --scope) [[ $# -ge 2 ]] || { usage; exit 2; }; SCOPE="$2"; shift 2 ;;
        --jobs) [[ $# -ge 2 ]] || { usage; exit 2; }; JOBS="$2"; shift 2 ;;
        --install-system-deps) INSTALL_SYSTEM=1; shift ;;
        --resolve) RESOLVE=1; shift ;;
        --fetch-only) FETCH_ONLY=1; shift ;;
        --help|-h) usage; exit 0 ;;
        *) echo "Unknown option: $1" >&2; usage; exit 2 ;;
    esac
done
case "$SCOPE" in
    python|ramulator|xyce|electrical|all) ;;
    *) echo "Invalid scope: $SCOPE" >&2; exit 2 ;;
esac
[[ "$JOBS" =~ ^[1-9][0-9]*$ ]] || { echo "--jobs must be a positive integer" >&2; exit 2; }
[[ "$(uname -s)" == "Linux" ]] || { echo "Use an Ubuntu/Debian GitHub Codespace." >&2; exit 2; }

LOGDIR="$ROOT/results/setup"
mkdir -p "$LOGDIR" "$ROOT/external" "$ROOT/.toolchain"
exec > >(tee "$LOGDIR/setup.log") 2>&1
trap 'code=$?; echo "Setup stopped at line ${LINENO} (exit ${code}). See results/setup/setup.log." >&2; exit "$code"' ERR

echo "RP-VTrack setup | scope=$SCOPE | $(date -u +%FT%TZ)"

install_system() {
    command -v apt-get >/dev/null || { echo "apt-get unavailable; install prerequisites manually." >&2; return 1; }
    local -a elevate=()
    if (( EUID != 0 )); then
        command -v sudo >/dev/null || { echo "sudo unavailable." >&2; return 1; }
        elevate=(sudo)
    fi
    local -a packages=(git python3 python3-venv python3-dev build-essential cmake ninja-build pkg-config)
    "${elevate[@]}" apt-get update
    "${elevate[@]}" apt-get install -y --no-install-recommends "${packages[@]}"
}
if (( INSTALL_SYSTEM )); then install_system; fi

# Use a repo-local environment. Python 3.11/3.12 is the supported research baseline.
PYTHON_BIN="${PYTHON_BIN:-python3}"
command -v "$PYTHON_BIN" >/dev/null || { echo "Python 3.11/3.12 not found." >&2; exit 1; }
"$PYTHON_BIN" -c 'import sys; assert sys.version_info[:2] in ((3,11),(3,12)), "Use Python 3.11 or 3.12"'
if [[ ! -x "$ROOT/.venv/bin/python" ]]; then
    "$PYTHON_BIN" -m venv "$ROOT/.venv"
fi
PY="$ROOT/.venv/bin/python"
"$PY" -c 'import sys; assert sys.version_info[:2] in ((3,11),(3,12)), "Existing .venv uses unsupported Python"'
export PATH="$ROOT/.venv/bin:$PATH"
export MPLBACKEND=Agg
"$PY" -m pip install --disable-pip-version-check -r "$ROOT/requirements.txt"
"$PY" -m pip install --disable-pip-version-check --no-build-isolation --no-deps -e "$ROOT"
"$PY" -m pip check
"$PY" -m pip freeze > "$LOGDIR/python_freeze.txt"
if command -v dpkg-query >/dev/null; then
    # Capture the host actually used, not a fabricated OS lock.
    dpkg-query -W -f='${Package}\t${Version}\n' > "$LOGDIR/system_packages.tsv"
fi

declare -a resolution=()
if (( RESOLVE )); then resolution=(--resolve); fi
checkout() {
    "$PY" "$ROOT/scripts/verify_tools.py" checkout --tool "$1" "${resolution[@]}"
}
source_path() {
    "$PY" "$ROOT/scripts/verify_tools.py" source-path --tool "$1"
}
require_command() {
    command -v "$1" >/dev/null || { echo "Missing tool: $1. Use --install-system-deps." >&2; return 1; }
}
native_requirements() {
    require_command git; require_command cmake; require_command g++; require_command make
}

prepare_ramulator() {
    checkout ramulator
    (( FETCH_ONLY )) && return 0
    native_requirements
    local src
    src="$(source_path ramulator)"
    [[ -f "$src/examples/example_config.py" ]] || {
        echo "Pinned Ramulator is not the expected 2.1 Python API layout. Review upstream revision." >&2; return 1;
    }
    cmake -S "$src" -B "$src/build" \
        -DCMAKE_BUILD_TYPE=Release \
        -DRAMULATOR_PYTHON_BINDINGS=ON \
        -DPython_EXECUTABLE="$PY" \
        -DPython3_EXECUTABLE="$PY"
    cmake --build "$src/build" --parallel "$JOBS"
    # The upstream 2.1 guide supports PYTHONPATH=python instead of editable install.
    PYTHONPATH="$src/python" "$PY" -c 'import ramulator; print("Ramulator import:", ramulator.__file__)'
}

prepare_xyce() {
    # The paper's image contains Xyce, ADMS and its dependencies.
    # Docker must already be enabled in the Codespace/runner.
    (( FETCH_ONLY )) && { echo "Fetch-only: no container pulled."; return 0; }
    "$PY" "$ROOT/scripts/verify_tools.py" pull-image "${resolution[@]}"
}

prepare_hybrid() {
    checkout hybrid
    "$PY" "$ROOT/scripts/verify_tools.py" inventory
    (( FETCH_ONLY )) && return 0
    prepare_xyce
    "$PY" "$ROOT/scripts/verify_tools.py" build-hybrid
}

case "$SCOPE" in
    python) ;;
    ramulator) prepare_ramulator ;;
    xyce) prepare_xyce ;;
    electrical) prepare_hybrid ;;
    all) prepare_ramulator; prepare_hybrid ;;
esac

if (( FETCH_ONLY )); then
    echo "Fetch-only stage completed. Native tools have not been verified."
    exit 0
fi

"$PY" -m pip freeze > "$LOGDIR/python_freeze.txt"
"$PY" "$ROOT/scripts/verify_tools.py" verify --scope "$SCOPE" --timeout 600
echo "Selected setup and verification scope passed."
