#!/bin/sh
# Install Fist KB into one project (macOS, Linux; on Windows use install.ps1).
#
# From a checkout:  sh install.sh [PROJECT] [installer options]
# From GitHub:      curl -LsSf https://raw.githubusercontent.com/lordfist/Fist.KBSkill/main/install.sh | sh -s -- [PROJECT] [options]
#
# PROJECT defaults to the current directory. Options are passed to scripts/install_project.py
# (--with-mcp, --with-viewer, --no-hook, --allow-writes, --dry-run, --uninstall, ...; see --help).
# Uses Python 3.11+ from PATH (or FIST_KB_PYTHON). Without one, it prepares a private Python with uv inside
# PROJECT/.fist-kb, downloading uv there first if uv is not on PATH. Nothing is installed outside the project.
# FIST_KB_REPO (owner/name) and FIST_KB_REF (branch or tag) choose what is downloaded when not run from a checkout.
set -eu

repo=${FIST_KB_REPO:-lordfist/Fist.KBSkill}
ref=${FIST_KB_REF:-main}
uv_version=0.13.5

project=.
case ${1:-} in
    ""|-*) ;;
    *) project=$1; shift ;;
esac
project=$(CDPATH= cd -- "$project" && pwd) || { echo "Fist KB: no such project directory" >&2; exit 2; }

tmp=
cleanup() { if [ -n "$tmp" ]; then rm -rf "$tmp"; fi; }
trap cleanup EXIT INT TERM

source_dir=
case $0 in
    *install.sh)
        here=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
        if [ -f "$here/scripts/install_project.py" ]; then source_dir=$here; fi ;;
esac
has_python() { "$1" -I -B -c 'import sys; sys.exit(sys.version_info < (3, 11))' >/dev/null 2>&1; }

private=$project/.fist-kb
saved_python=
if [ -f "$private/python/.fist-kb-interpreter" ]; then
    entry=$(cat "$private/python/.fist-kb-interpreter")
    case $entry in ""|/*|*..*) ;; *) saved_python=$private/python/$entry ;; esac
fi
python=
for candidate in "${FIST_KB_PYTHON:-}" "$saved_python" python3 python; do
    if [ -n "$candidate" ] && has_python "$candidate"; then python=$candidate; break; fi
done

for option in "$@"; do
    if [ "$option" = --dry-run ] && { [ -z "$source_dir" ] || [ -z "$python" ]; }; then
        echo 'A detailed dry run needs a local checkout and Python 3.11+. No download or project change was made.' >&2
        exit 2
    fi
    if [ "$option" = --uninstall ] && [ -z "$python" ]; then
        echo 'Uninstall needs Python 3.11+. No software was downloaded.' >&2
        exit 2
    fi
done
if [ -z "$source_dir" ]; then
    tmp=$(mktemp -d)
    echo "Fist KB: downloading $repo@$ref" >&2
    curl -LsSf "https://codeload.github.com/$repo/tar.gz/$ref" | tar -xzf - -C "$tmp"
    for item in "$tmp"/*; do source_dir=$item; done
fi

if [ -z "$python" ]; then
    for target in "$private/python" "$private/bin" "$project"/.claude/skills/fist-kb*/SKILL.md "$project"/.agents/skills/fist-kb*/SKILL.md; do
        if [ -e "$target" ] || [ -L "$target" ] || [ -L "$private" ]; then
            echo "Preserved existing project files. Supply Python 3.11+ to preview and install." >&2
            exit 2
        fi
    done
    uv=$(command -v uv || true)
    if [ -z "$uv" ]; then
        echo "Fist KB: no Python 3.11+ or uv found; downloading uv $uv_version into $private/bin" >&2
        mkdir -p "$private/bin"
        # Unmanaged: no receipt in ~/.config, no PATH or shell profile changes.
        curl -LsSf "https://astral.sh/uv/$uv_version/install.sh" | env UV_UNMANAGED_INSTALL="$private/bin" sh >&2
        uv=$private/bin/uv
    fi
    echo "Fist KB: preparing a private Python in $private/python" >&2
    [ -n "$tmp" ] || tmp=$(mktemp -d)
    # A temporary cache, removed on exit, keeps uv from creating ~/.cache/uv.
    export UV_PYTHON_INSTALL_DIR="$private/python" UV_CACHE_DIR="$tmp/uv-cache"
    "$uv" python install --no-bin 3.12 >&2
    python=$("$uv" python find --managed-python 3.12)
    case $python in "$private/python/"*) printf '%s\n' "${python#"$private/python/"}" > "$private/python/.fist-kb-interpreter" ;; *) echo 'Unexpected bootstrap interpreter path' >&2; exit 2 ;; esac
    unset UV_PYTHON_INSTALL_DIR UV_CACHE_DIR
fi

"$python" "$source_dir/scripts/install_project.py" "$project" "$@"
