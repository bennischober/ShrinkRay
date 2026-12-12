#!/usr/bin/env bash
# The product's surface, derived from the code at HEAD: every command and flag,
# route, dashboard page, terminal screen, config key, environment variable,
# verdict string and document. The sweep's ledger gets one row per line printed
# here, so a surface added since the last sweep cannot be skipped unnoticed.
#
# Every section is a best-effort read of where things live today. A section
# that prints nothing means the code moved: find its new home, add its rows to
# the ledger by hand, and name this script's gap in the report's follow-up
# work (a sweep edits no tracked file) - an empty section is never "nothing to
# test".
#
# Usage: inventory.sh            (prints markdown checklist rows)
set -uo pipefail
case "${1:-}" in -h | --help) awk 'NR > 1 && !/^#/ { exit } NR > 1 { sub(/^# ?/, ""); print }' "$0"; exit 0 ;; esac
. "$(dirname "$0")/lib.sh"
cd "$REPO" || exit 2

section() { printf '\n## %s\n' "$1"; }
rows() { sed 's/^/- [ ] /'; }
# A section whose reader crashed must not pass for a short section: its error
# is printed as an alarm line, not as checklist rows.
py_rows() {
    local out
    if out="$(uv run --quiet python - 2>&1)"; then
        printf '%s\n' "$out" | rows
    else
        printf '%s\n' "$out" | sed 's/^/    /'
        echo "**INVENTORY ERROR: the section above did not complete - add its rows to the ledger by hand and name the gap in the report**"
    fi
}

section "CLI commands and flags (from the Typer app, including hidden commands)"
py_rows <<'PY'
import typer.main
from shrinkray.__main__ import app

group = typer.main.get_command(app)
for option in group.params:
    print(f"shrinkray {' / '.join(option.opts)}")
for name, command in sorted(group.commands.items()):
    hidden = " (hidden)" if command.hidden else ""
    print(f"shrinkray {name}{hidden}")
    for param in command.params:
        if param.param_type_name == "option":
            # a boolean pair (--x/--no-x) is two behaviours: list both
            label = " / ".join([*param.opts, *param.secondary_opts])
        else:
            label = f"<{param.name}>"
            # the argument's help names its accepted values where there is a fixed set
            choices = getattr(getattr(param, "type", None), "choices", None)
            if choices:
                label += " one of: " + ", ".join(map(str, choices))
            elif getattr(param, "help", None):
                # a free-text argument often names its values only in its help
                label += f" (help: {param.help[:110]})"
        hidden = " (hidden)" if getattr(param, "hidden", False) else ""
        print(f"shrinkray {name} {label}{hidden}")
PY

section "Server routes (src/shrinkray/server)"
grep -rhoE '@(app|router)\.(get|post|put|patch|delete)\("[^"]+"' src/shrinkray/server |
    sed -E 's/@(app|router)\.([a-z]+)\("([^"]+)"/\U\2\E \3/' | sort -u | rows

section "Dashboard pages (ui/src/lib/pages) - each at every state, width and theme"
find ui/src/lib/pages -name '*Page.svelte' -printf '%f\n' 2>/dev/null | sort | rows

section "Dashboard hash routes (App.svelte's page list, plus routes the code links to)"
{
    # the navigation's own list, e.g. const PAGES: Page[] = ['overview', ...]
    grep -hE "const PAGES" ui/src/App.svelte 2>/dev/null | grep -oE "'[a-z]+'" | tr -d "'" | sed 's|^|#/|'
    # hash links in code, not in comments
    grep -rhE "#/[a-z]+" ui/src --include='*.svelte' --include='*.ts' --exclude='*.test.ts' 2>/dev/null |
        grep -vE "^\s*(//|\*|/\*)" | grep -oE "#/[a-z]+"
} | sort -u | rows

section "Terminal UI (shrinkray setup): screens, key bindings, buttons, fields"
grep -nE '^class .*(Screen|App)\b|\("[a-z+_]+", "[a-z_.]+", "[^"]+"\)' src/shrinkray/tui.py 2>/dev/null |
    sed -E 's/^([0-9]+):\s*/tui.py:\1 /' | rows
# buttons are where the control actions live (pause has no key binding)
grep -nE 'Button\("' src/shrinkray/tui.py 2>/dev/null | sed -E 's/^([0-9]+):\s*/tui.py:\1 /' | cut -c1-150 | rows
grep -nE '^\s+Field\(' src/shrinkray/tui.py 2>/dev/null | sed -E 's/^([0-9]+):\s*/tui.py:\1 /' | cut -c1-150 | rows

section "Config keys (ConfigModel): each one - default, bounds, and what refuses a bad value"
py_rows <<'PY'
from shrinkray.config import ConfigModel

schema = ConfigModel.model_json_schema()
defs = schema.get("$defs", {})
BOUNDS = ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "minItems", "enum")


def section_of(spec):
    """The referenced sub-model of a field, through Optional/anyOf wrappers."""
    for candidate in [spec, *spec.get("anyOf", []), *spec.get("allOf", [])]:
        ref = candidate.get("$ref", "")
        if ref:
            return defs.get(ref.rsplit("/", 1)[-1])
    return None


def walk(prefix, model):
    for key, field in model.get("properties", {}).items():
        nested = section_of(field)
        if nested is not None:
            walk(f"{prefix}{key}.", nested)
            continue
        bounds = ", ".join(f"{k}={field[k]}" for k in BOUNDS if k in field)
        print(f"{prefix}{key} (default {field.get('default')!r}{'; ' + bounds if bounds else ''})")


walk("", schema)
PY

section "Environment variables read anywhere (code, image, compose, docs)"
grep -rhoE '\b(SHRINKRAY_[A-Z_]+|PUID|PGID|UMASK|TZ)\b' src Dockerfile docker-compose.yml tools docs README.md 2>/dev/null |
    sort | uniq -c | sort -rn | awk '{printf "%s (%s mentions)\n", $2, $1}' | rows

section "Verdict and skip reasons the engine can record - each must be producible and readable"
grep -rhoE '(skipped_reason|skip_reason|"reason")\s*[=:]\s*f?"[^"]+"' src/shrinkray 2>/dev/null |
    sed -E 's/.*"([^"]+)"$/\1/' | sort -u | rows

section "Hard invariants (AGENTS.md) - each needs at least one probe that could break it"
# only the numbered list under "## Hard invariants", up to the next heading
awk '/^## Hard invariants/{on=1; next} /^## /{on=0} on' AGENTS.md |
    grep -E '^[0-9]+\. \*\*' | sed -E 's/^([0-9]+)\. \*\*([^*]+)\*\*.*/\1. \2/' | rows

section "Documents whose claims are checked against behaviour (invariant 12)"
git ls-files '*.md' '.github/ISSUE_TEMPLATE/*.yml' ':!:CHANGELOG.md' ':!:tests' ':!:.claude' |
    while IFS= read -r file; do printf '%s (%s lines)\n' "$file" "$(wc -l <"$file")"; done | rows
printf -- '- [ ] CHANGELOG.md, the [Unreleased] section only\n'

section "Deployment files"
for file in Dockerfile docker-compose.yml container-config.json config.json install.ps1 .devcontainer/*; do
    [ -e "$file" ] && printf '%s\n' "$file"
done | rows
