#!/bin/sh
# One-step setup: Python environment, protection hook, RDL schema, workspace and checks.
# Safe to rerun. Usage: sh scripts/setup/bootstrap.sh
set -eu

step() {
  printf '\n==> %s\n' "$1"
}

need() {
  if ! command -v "$1" >/dev/null 2>&1; then
    printf 'Missing prerequisite: %s. %s\n' "$1" "$2" >&2
    exit 1
  fi
}

need git "Install Git from https://git-scm.com/downloads."

# uv is installed by default with Astral's official installer when it is missing. Set
# ORA2PBI_NO_UV_INSTALL=1 to forbid that and install uv yourself.
add_uv_to_path() {
  for folder in "${UV_INSTALL_DIR:-}" "${XDG_BIN_HOME:-}" "$HOME/.local/bin" "$HOME/.cargo/bin"; do
    if [ -n "$folder" ] && [ -x "$folder/uv" ]; then
      PATH="$folder:$PATH"
      export PATH
      return 0
    fi
  done
}
manual_uv="Install uv from https://docs.astral.sh/uv/getting-started/installation/ and rerun."
if ! command -v uv >/dev/null 2>&1; then
  add_uv_to_path
fi
if ! command -v uv >/dev/null 2>&1; then
  if [ -n "${ORA2PBI_NO_UV_INSTALL:-}" ]; then
    printf 'Missing prerequisite: uv. %s\n' "$manual_uv" >&2
    exit 1
  fi
  step "Installing uv with the official installer from https://astral.sh/uv"
  if command -v curl >/dev/null 2>&1; then
    curl -LsSf https://astral.sh/uv/install.sh | sh || true
  elif command -v wget >/dev/null 2>&1; then
    wget -qO- https://astral.sh/uv/install.sh | sh || true
  else
    printf 'Neither curl nor wget is available to download uv. %s\n' "$manual_uv" >&2
    exit 1
  fi
  add_uv_to_path
  if ! command -v uv >/dev/null 2>&1; then
    printf 'The uv installer did not finish. %s\n' "$manual_uv" >&2
    exit 1
  fi
  printf '%s\n' "uv is installed. Open a new terminal afterwards so that uv is on your PATH."
fi
if ! repo_root="$(git rev-parse --show-toplevel 2>/dev/null)"; then
  printf '%s\n' "Run this script from a clone of the repository (git clone). A downloaded ZIP cannot be protected against committing customer files." >&2
  exit 1
fi
cd "$repo_root"

# uv sync downloads from the URLs recorded in uv.lock. Networks that allow only
# an organisation's package mirror (UV_DEFAULT_INDEX) need the locked versions
# installed through that index instead. Errors are checked explicitly because
# set -e does not apply inside a function called from an if condition.
install_locked_versions() {
  if [ ! -x .venv/bin/python ] && [ ! -x .venv/Scripts/python.exe ]; then
    uv venv --python 3.12 .venv || return 1
  fi
  requirements="$(mktemp)" || return 1
  uv export --quiet --frozen --extra dev --no-hashes --no-emit-project \
    --format requirements-txt -o "$requirements" \
    && uv pip install --python .venv -r "$requirements" \
    && uv pip install --python .venv --no-deps -e .
  status=$?
  rm -f "$requirements"
  return "$status"
}

step "Creating the Python 3.12 environment"
if ! uv sync --locked --extra dev; then
  printf '%s\n' "uv sync failed; installing the locked versions through the configured package index." >&2
  if ! install_locked_versions; then
    printf '%s\n' "Could not install the Python packages. If your network blocks files.pythonhosted.org, set UV_DEFAULT_INDEX to your organisation's package mirror and rerun." >&2
    exit 1
  fi
fi

step "Installing the customer-data protection hook"
if ! sh scripts/setup/install-hook.sh; then
  printf '%s\n' "Follow the message above, then rerun this script." >&2
  exit 1
fi

step "Downloading the RDL schema for local checks (optional)"
if ! uv run --no-sync python scripts/setup/fetch_rdl_schema.py; then
  printf '%s\n' "Continuing without it; static checks will report the schema check as not run."
fi

step "Downloading the Power BI project schemas for local checks (optional)"
if ! uv run --no-sync python scripts/setup/fetch_pbir_schemas.py; then
  printf '%s\n' "Continuing without them; project checks will report the schema check as not run."
fi

step "Creating the workspace folders and local configuration"
uv run --no-sync ora2pbi init

step "Checking for Oracle Forms and Reports (needed to extract XML from .rdf files)"
if [ -n "${ORA2PBI_RWCONVERTER:-}" ] || command -v rwconverter.sh >/dev/null 2>&1 \
    || command -v rwconverter >/dev/null 2>&1; then
  printf '%s\n' "Oracle Reports converter found."
else
  printf '%s\n' "Warning: no Oracle Reports converter (rwconverter.sh) was found. Install Oracle Forms and Reports (12c or later), or set ORA2PBI_RWCONVERTER to an existing converter, before migrating .rdf reports, or extract their XML on another machine; see docs/rdf-extraction.md#install-oracle-forms-and-reports-first. Reports already exported as XML do not need it." >&2
fi

step "Checking the installation"
uv run --no-sync ora2pbi doctor
uv run --no-sync ora2pbi security verify

cat <<'NEXT'

Setup complete. Next steps:
  1. Optional: try the synthetic examples with  uv run ora2pbi init --examples
  2. Otherwise copy your Oracle Reports XML exports into input/oracle-reports/
     and your database catalogue export into input/database-schema/.
  3. In VS Code, open Copilot Chat, choose the migration-orchestrator agent and ask:
       Migrate my reports
NEXT
