#!/usr/bin/env bash
# Installs the global SessionStart hook that injects this method into
# every Devin CLI session on this machine, in any project — no
# per-project configuration needed.
#
# Usage: ./install.sh
set -euo pipefail

if ! command -v jq >/dev/null 2>&1; then
  echo "ERROR: jq is required and was not found. Install it first:" >&2
  echo "  Debian/Ubuntu: sudo apt-get install -y jq" >&2
  echo "  macOS:         brew install jq" >&2
  exit 1
fi

DEVIN_DIR="$HOME/.devin"
DOCS_DIR="$DEVIN_DIR/evidence"
HOOKS_DIR="$DEVIN_DIR/hooks"
DEVIN_CONFIG="${XDG_CONFIG_HOME:-$HOME/.config}/devin/config.json"
LEGACY_HOOKS="$DEVIN_DIR/hooks.v1.json"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
METHOD_DIR="$(cd "$SCRIPT_DIR/../method" && pwd)"

mkdir -p "$DOCS_DIR" "$HOOKS_DIR"

# 1. Copy the global docs (warn instead of overwriting if a different
#    version already exists). Operational docs are optional so this package
#    stays tool-agnostic; the hook injects them when they are installed.
for doc in EVIDENCE.md ENFORCEMENT_MODEL.md ENFORCEMENT_CHECKLIST.md README_SESSIONS.md; do
  source="$METHOD_DIR/$doc"
  dest="$DOCS_DIR/$doc"
  if [ ! -f "$source" ]; then
    continue
  fi
  if [ -f "$dest" ] && ! diff -q "$source" "$dest" >/dev/null 2>&1; then
    echo "WARNING: $dest already exists and differs from this package — not overwriting."
    echo "         Review manually: diff '$source' '$dest'"
  else
    cp "$source" "$dest"
    echo "OK  $dest"
  fi
done

# 2. Copy the hook scripts. protocol-header.sh is the canonical one in method/.
for source in "$SCRIPT_DIR/hooks/session-start-protocol-global.sh" "$METHOD_DIR/protocol-header.sh"; do
  script="$(basename "$source")"
  cp "$source" "$HOOKS_DIR/$script"
  chmod +x "$HOOKS_DIR/$script"
  echo "OK  $HOOKS_DIR/$script"
done

# 2a. Copy protocol-search.sh next to protocol-header.sh; the generated
#     header prints its full path so the command works outside PATH too.
if [ -f "$METHOD_DIR/protocol-search.sh" ]; then
  cp "$METHOD_DIR/protocol-search.sh" "$HOOKS_DIR/protocol-search.sh"
  chmod +x "$HOOKS_DIR/protocol-search.sh"
  echo "OK  $HOOKS_DIR/protocol-search.sh"
fi

# 3. Register in Devin's user config. NOT ~/.devin/hooks.v1.json: Devin only
#    finds that file by walking up from the working directory to the repository
#    root, so inside any git repository under $HOME it was never loaded.
#    Devin also imports ~/.claude/settings.json; when the Claude Code Evidence
#    hooks are there, registering them again would inject everything twice.
CLAUDE_SETTINGS="$HOME/.claude/settings.json"
mkdir -p "$(dirname "$DEVIN_CONFIG")"
[ -f "$DEVIN_CONFIG" ] || echo '{"version": 1}' > "$DEVIN_CONFIG"

CLAUDE_COVERS=false
if [ -f "$CLAUDE_SETTINGS" ] \
  && jq -e '[.hooks.SessionStart[]?.hooks[]?.command] | any(test("session-start-protocol-global"))' "$CLAUDE_SETTINGS" >/dev/null \
  && jq -e '[.hooks.PostToolUse[]?.hooks[]?.command] | any(test("protocol-header"))' "$CLAUDE_SETTINGS" >/dev/null \
  && ! jq -e '.read_config_from.claude == false' "$DEVIN_CONFIG" >/dev/null; then
  CLAUDE_COVERS=true
fi

# Drop earlier Evidence entries (every other hook is kept), then add ours.
STRIP='def strip: with_entries(.value |= (map(.hooks |= map(select((.command // "") | test("(session-start-protocol-global|protocol-header)\\.sh") | not)))
  | map(select((.hooks | length) > 0)))) | with_entries(select((.value | length) > 0));'

rewrite() { # FILE JQ-PROGRAM: keep a backup, keep the file mode, never write a partial file
  local tmp
  tmp="$(mktemp)"
  jq --arg start "bash $HOOKS_DIR/session-start-protocol-global.sh" --arg header "bash $HOOKS_DIR/protocol-header.sh hook" \
    --argjson covers "$CLAUDE_COVERS" "$STRIP $2" "$1" > "$tmp"
  if ! cmp -s "$tmp" "$1"; then
    cp -p "$1" "$1.bak-evidence"
    cat "$tmp" > "$1"
  fi
  rm -f "$tmp"
}

rewrite "$DEVIN_CONFIG" '
  def entry($cmd): {matcher: "", hooks: [{type: "command", command: $cmd, timeout: 15}]};
  .hooks = ((.hooks // {}) | strip)
  | if $covers then . else
      .hooks.SessionStart += [entry($start)]
      | .hooks.UserPromptSubmit += [entry($header)]
      | .hooks.PostToolUse += [entry($header)]
    end
  | .hooks.PostCompaction += [entry($header)]'
[ -f "$LEGACY_HOOKS" ] && rewrite "$LEGACY_HOOKS" 'strip'

if [ "$CLAUDE_COVERS" = true ]; then
  echo "OK  $DEVIN_CONFIG (Devin imports the Claude Code hooks; added only PostCompaction)"
  echo "    Rerun this installer if you later remove the Claude Code hooks."
else
  echo "OK  $DEVIN_CONFIG (SessionStart, UserPromptSubmit, PostToolUse and PostCompaction)"
fi

echo
echo "Done. Confirmed working pattern (tested against a real Devin CLI"
echo "session, not assumed): run 'devin -p \"...\"' in any project on this"
echo "machine and ask it to quote something from ENFORCEMENT_MODEL.md."
echo
echo "This guarantees the docs are DELIVERED to every session. It does not"
echo "guarantee they are FOLLOWED — see ../method/ENFORCEMENT_MODEL.md."
echo
echo "For project-specific critical rules (not just this global method),"
echo "use ../devin/rules/PROJECT_RULE_TEMPLATE.md instead — per-project"
echo "Windsurf-format rules, which is a separate mechanism from this hook."
