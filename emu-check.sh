#!/usr/bin/env bash
# Run the MT7621 main-stage scenario. Exit 0 is NOT a physical-board guarantee.
set -euo pipefail
repo_dir=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
if (($# < 1)); then
    echo "Usage: bash emu-check.sh image.bin [--elf matching-u-boot.elf] [emulator options]" >&2
    exit 2
fi
image=$1
shift
python_bin=${MT7621EMU_PYTHON:-}
if [[ -z "$python_bin" ]]; then
    venv_dir=${XDG_CACHE_HOME:-$HOME/.cache}/mt7621emu/venv
    if [[ ! -x "$venv_dir/bin/python" ]]; then
        python3 -m venv "$venv_dir"
        "$venv_dir/bin/python" -m pip install 'unicorn==2.1.4'
    fi
    python_bin=$venv_dir/bin/python
fi
extra=()
if [[ " $* " != *" --elf "* && " $* " != *" --elf="* ]]; then
    if [[ -f "$(dirname "$image")/u-boot.elf" ]]; then
        extra+=(--elf "$(dirname "$image")/u-boot.elf")
    fi
fi
exec "$python_bin" "$repo_dir/tools/mt7621emu.py" "$image" "${extra[@]}" "$@"
