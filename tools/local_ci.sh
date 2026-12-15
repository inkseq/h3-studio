#!/usr/bin/env bash
# Copy this checkout (uncommitted changes included) to the Linux filesystem and
# run tools/local_ci.py there. Run inside WSL/Linux, or from Windows:
#   wsl.exe -e bash tools/local_ci.sh [--full] [--jobs N] [--only gate,gate]
# `tools/local_ci.sh release ...` runs tools/local_release.py on the same copy.
# Env: LOCAL_CI_PYTHON (default ~/h3venv/bin/python), LOCAL_CI_HOME (~/h3-local-ci).
set -euo pipefail

tool=local_ci.py
if [ "${1:-}" = release ]; then tool=local_release.py; shift; fi
src=$(cd "$(dirname "$0")/.." && pwd)
python=${LOCAL_CI_PYTHON:-$HOME/h3venv/bin/python}
home=${LOCAL_CI_HOME:-$HOME/h3-local-ci}

# Resolve the git directory. A Windows worktree's .git file holds "gitdir: C:/...".
to_linux() { case "$1" in [A-Za-z]:/*) d=${1:0:1}; echo "/mnt/${d,,}${1:2}";; *) echo "$1";; esac; }
if [ -f "$src/.git" ]; then
  gitdir=$(to_linux "$(sed -n 's/^gitdir: //p' "$src/.git" | tr -d '\r')")
else
  gitdir=$src/.git
fi
common=$(cd "$gitdir" && cd "$(cat commondir 2>/dev/null || echo .)" && pwd)
head=$(git --git-dir="$gitdir" rev-parse HEAD)
# Turn on the pre-push gate for this clone if nobody has yet.
git --git-dir="$common" config core.hooksPath >/dev/null \
  || git --git-dir="$common" config core.hooksPath tools/git-hooks

dest=$home/$(basename "$src")
mkdir -p "$dest"
[ -d "$dest/.git" ] || git -C "$dest" init -q
# /mnt/c shows every file as executable; compare content, not mode bits.
git -C "$dest" config core.fileMode false
git -C "$dest" fetch -q --no-tags "$common" \
  '+refs/heads/*:refs/remotes/src/*' '+refs/remotes/origin/main:refs/remotes/origin/main'
git -C "$dest" -c advice.detachedHead=false checkout -q --force --detach "$head"
# Overlay the working tree as it is, so uncommitted edits are tested too.
rsync -a --delete --exclude=.git --exclude=node_modules --exclude=local-ci \
  --exclude=local-release --exclude=.build-cache \
  --exclude=__pycache__ --exclude='*.pyc' "$src/" "$dest/"

# `wsl.exe -e bash` is not an interactive shell, so nvm has put no Node on PATH. Without one,
# every gate that runs JavaScript fails after the whole run. Use the newest Node nvm has.
if ! command -v node >/dev/null 2>&1; then
  nvm_bin=$(ls -d "$HOME"/.nvm/versions/node/v*/bin 2>/dev/null | sort -V | tail -1)
  [ -n "$nvm_bin" ] && [ -x "$nvm_bin/node" ] && export PATH="$nvm_bin:$PATH"
fi
command -v node >/dev/null 2>&1 || { echo "local CI needs Node on PATH (none found, also not under ~/.nvm)" >&2; exit 2; }

cd "$dest"
echo "$tool in $dest (node $(node --version))"
set +e
"$python" tools/$tool "$@"
code=$?
set -e
# Bring the receipt and logs back next to the source checkout. Release
# artifacts stay on the Linux side; only their plan comes back.
mkdir -p "$src/local-ci"
cp -r "$dest/local-ci/." "$src/local-ci/"
for plan in "$dest"/local-release/*/plan.json; do
  [ -f "$plan" ] || continue
  name=$(basename "$(dirname "$plan")")
  mkdir -p "$src/local-release/$name"
  cp "$plan" "$src/local-release/$name/"
done
exit $code
