#!/usr/bin/env bash
# The Devin installer, against a temporary HOME: where it registers, what it keeps, rerun.
set -uo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"; PASS=0; FAIL=0
check() { if eval "$2" >/dev/null 2>&1; then echo "PASS: $1"; PASS=$((PASS+1)); else echo "FAIL: $1"; FAIL=$((FAIL+1)); fi; }
T="$(mktemp -d)"; trap 'rm -rf "$T"' EXIT
install() { HOME="$1" XDG_CONFIG_HOME="$1/.config" bash "$ROOT/devin/install.sh" >/dev/null; }
count() { jq "[.hooks.$2[]?.hooks[]?.command | select(test(\"$3\"))] | length" "$1/.config/devin/config.json"; }

A="$T/devin-only"; mkdir -p "$A/.config/devin" "$A/.devin"
printf '{"version":1,"theme_mode":"dark","hooks":{"Stop":[{"matcher":"","hooks":[{"type":"command","command":"keep-me.sh"}]}]}}' > "$A/.config/devin/config.json"
chmod 600 "$A/.config/devin/config.json"
printf '{"PostToolUse":[{"matcher":"","hooks":[{"type":"command","command":"bash %s/.devin/hooks/protocol-header.sh hook"}]}]}' "$A" > "$A/.devin/hooks.v1.json"
install "$A"; install "$A"
for e in SessionStart UserPromptSubmit PostToolUse PostCompaction; do check "devin only: one $e hook after two runs" '[ "$(count "$A" $e "devin/hooks")" = 1 ]'; done
check "other hooks and settings kept" '[ "$(count "$A" Stop keep-me)" = 1 ] && jq -e ".theme_mode == \"dark\"" "$A/.config/devin/config.json"'
check "file mode kept" '[ "$(stat -c %a "$A/.config/devin/config.json")" = 600 ]'
check "legacy registration removed" '! grep -q protocol-header "$A/.devin/hooks.v1.json"'
check "installed header script is the canonical one" 'cmp "$ROOT/method/protocol-header.sh" "$A/.devin/hooks/protocol-header.sh"'

B="$T/with-claude"; mkdir -p "$B/.claude" "$B/.config/devin"
printf '{"hooks":{"SessionStart":[{"hooks":[{"type":"command","command":"bash x/session-start-protocol-global.sh"}]}],"PostToolUse":[{"hooks":[{"type":"command","command":"bash x/protocol-header.sh hook"}]}]}}' > "$B/.claude/settings.json"
printf '{"version":1,"hooks":{"SessionStart":[{"matcher":"","hooks":[{"type":"command","command":"bash x/session-start-protocol-global.sh"}]}]}}' > "$B/.config/devin/config.json"
install "$B"
check "with Claude hooks: nothing registered twice" '[ "$(count "$B" SessionStart protocol)$(count "$B" UserPromptSubmit protocol)$(count "$B" PostToolUse protocol)" = 000 ]'
check "with Claude hooks: PostCompaction added" '[ "$(count "$B" PostCompaction devin/hooks)" = 1 ]'

P="$T/proj"; mkdir -p "$P"; printf '# P\n\n## 1. Testable hypotheses\n\n**Status:** Phase 1\n' > "$P/EVIDENCE_PROTOCOL.md"
h() { printf '{"cwd":"%s","hook_event_name":"%s","session_id":"s"}' "$P" "$1" | XDG_CACHE_HOME="$T/cache" bash "$A/.devin/hooks/protocol-header.sh" hook; }
check "header once, then quiet" '[ -n "$(h UserPromptSubmit)" ] && [ -z "$(h PostToolUse)" ]'
check "PostCompaction prints nothing" '[ -z "$(h PostCompaction)" ]'
check "sent again after a compaction, once" '[ -n "$(h PostToolUse)" ] && [ -z "$(h PostToolUse)" ]'
echo "Results: $PASS passed, $FAIL failed"; [ "$FAIL" -eq 0 ]
