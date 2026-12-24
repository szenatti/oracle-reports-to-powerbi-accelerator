#!/bin/sh
set -eu

repo_root="$(git rev-parse --show-toplevel)"
hook_path="$(git -C "$repo_root" rev-parse --git-path hooks/pre-commit)"
case "$hook_path" in
  /*|[A-Za-z]:[/\\]*) ;;
  *) hook_path="$repo_root/$hook_path" ;;
esac

# core.hooksPath can point to a folder shared by every repository on the computer. The hook
# runs a script from this repository, so installing it there would block commits everywhere.
physical() {
  if [ -d "$1" ]; then (cd "$1" && pwd -P); else printf '%s\n' "$1"; fi
}
hook_folder="$(physical "$(dirname "$hook_path")")"
git_folder="$(cd "$repo_root" && physical "$(git rev-parse --git-common-dir)")"
case "$hook_folder/" in
  "$(physical "$repo_root")"/*|"$git_folder"/*) ;;
  *)
    printf '%s\n' \
      "Git's core.hooksPath setting puts hooks in a folder outside this repository:" \
      "  $hook_folder" \
      "Nothing was installed, because the hook would then run in your other repositories." \
      "To use this repository's own hooks folder, for this clone only, run:" \
      "  git config --local core.hooksPath \"$git_folder/hooks\"" \
      "then run this script again. Your shared hooks will not run in this clone." >&2
    exit 1
    ;;
esac
mkdir -p "$hook_folder"

action="Installed"
if [ -f "$hook_path" ]; then
  if ! grep -q 'ora2pbi-pre-commit' "$hook_path"; then
    printf '%s\n' "Refusing to overwrite an existing pre-commit hook: $hook_path" >&2
    exit 1
  fi
  action="Updated"
fi

temporary_hook="$(mktemp "${hook_path}.tmp.XXXXXX")"
trap 'rm -f "$temporary_hook"' EXIT HUP INT TERM
cat > "$temporary_hook" <<'HOOK'
#!/bin/sh
# ora2pbi-pre-commit
set -eu
repo_root="$(git rev-parse --show-toplevel)"
# Prefer the project environment; macOS and many Linux systems have no "python".
for candidate in "$repo_root/.venv/bin/python" "$repo_root/.venv/Scripts/python.exe" python3 python; do
  # The Windows Store "python3" alias exists but cannot run scripts, so check that it runs.
  if command -v "$candidate" >/dev/null 2>&1 && "$candidate" -c "import sys" >/dev/null 2>&1; then
    exec "$candidate" "$repo_root/scripts/security/pre_commit.py"
  fi
done
printf '%s\n' "ora2pbi pre-commit check needs Python 3; run the bootstrap script in scripts/setup first." >&2
exit 2
HOOK
if [ "$action" = "Updated" ] && cmp -s "$temporary_hook" "$hook_path"; then
  printf '%s\n' "ora2pbi protection hook is already installed."
  exit 0
fi
chmod +x "$temporary_hook"
mv "$temporary_hook" "$hook_path"
trap - EXIT HUP INT TERM
printf '%s\n' "$action ora2pbi protection hook in $hook_path"
