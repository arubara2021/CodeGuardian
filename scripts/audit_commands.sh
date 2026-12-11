#!/usr/bin/env bash
# Full cg command-surface audit. Read-mostly; keyless probes only.
set -u
REPO="${CODEGUARDIAN_REPO:-/mnt/c/Users/arun0/Videos/CodeGuardian}"
cd "$REPO" || exit 1
[ -f rust/Cargo.toml ] || { echo "FATAL: not the repo root"; exit 1; }
echo "repo: $(pwd)"
PASS_N=0; FAIL_N=0; FAILS=""
ok(){ PASS_N=$((PASS_N+1)); echo "PASS  $1"; }
bad(){ FAIL_N=$((FAIL_N+1)); FAILS="$FAILS|$1"; echo "FAIL  $1"; }
t(){ local id="$1" want="$2" tmo="$3"; shift 3
  timeout "$tmo" "$@" >/tmp/cga_out.txt 2>&1; local rc=$?
  if [ "$want" = "any" ] || [ "$rc" = "$want" ]; then ok "$id (rc=$rc)"
  else bad "$id (rc=$rc want=$want)"; sed -n '1,4p' /tmp/cga_out.txt | sed 's/^/      /'; fi; }
j(){ local id="$1"; shift
  timeout 90s "$@" >/tmp/cga_json.txt 2>/dev/null; local rc=$?
  if [ $rc -eq 0 ] && python -c "import json;json.load(open('/tmp/cga_json.txt'))" 2>/dev/null
  then ok "$id (json)"; else bad "$id (rc=$rc or bad json)"; fi; }

echo "== S0 source/binary state =="
grep -q "Agentic remediation is only reached" rust/crates/codeguardian-cli/src/hud.rs \
  && echo "INFO  hud.rs check-flow rewrite: APPLIED" || echo "INFO  hud.rs check-flow rewrite: NOT APPLIED"
grep -q "audit_tx" rust/crates/codeguardian-cli/src/hud.rs \
  && echo "INFO  hud.rs off-UI audit: APPLIED" || echo "INFO  hud.rs off-UI audit: NOT APPLIED"
grep -q "per-file-ignores" pyproject.toml \
  && echo "INFO  ruff BLE001 ignore: APPLIED" || echo "INFO  ruff BLE001 ignore: NOT APPLIED"
for f in rust/crates/codeguardian-cli/src/lib.rs rust/crates/codeguardian-cli/src/hud.rs; do
  [ "$f" -nt "$HOME/.cargo/bin/cg" ] && echo "INFO  STALE BINARY: $f newer than cg -> reinstall first"
done
python -m ruff check python/codeguardian/cli tests/unit/cli tests/integration/test_ui_daemon.py \
  >/dev/null 2>&1 && ok "ruff clean" || bad "ruff findings remain"

echo "== S1 help/version/aliases =="
t H1 0 10s cg --help
t H2 0 10s cg --version
t H3 0 10s cg run --help
t H4 0 10s cg verify --help
t H5 0 10s cg st --help

echo "== S2 daemon =="
t D1 0 15s cg daemon status
t D2 0 90s cg daemon restart
t D3 0 15s cg daemon logs -n 5
j D4 cg daemon status --json

echo "== S3 recon =="
t R1 0 120s cg recon --quiet
j R2 cg recon --json --limit 3
t R3 0 120s cg recon python/codeguardian/version.py --limit 3
t R4 0 120s cg recon --target python/codeguardian/version.py --quiet

echo "== S4 blast =="
t B1 any 150s cg blast python/codeguardian/version.py:get_version --quiet
t B2 any 240s cg blast --changed --quiet
t B3 0 240s cg blast --changed --band-override proceed --quiet
j B4 cg blast python/codeguardian/version.py --json

echo "== S5 verify =="
t V1 0 150s cg verify --target python/codeguardian/version.py --skip-tests
t V2 0 150s cg verify python/codeguardian/version.py --skip-tests
t V3 any 900s cg verify --skip-tests
j V4 cg verify --target python/codeguardian/version.py --skip-tests --json
t V5 0 150s cg verify --target python/codeguardian/version.py --skip-tests --sarif
python -c "import json;d=json.load(open('/tmp/cga_out.txt'));assert d['version']=='2.1.0'" 2>/dev/null \
  && ok "V6 sarif envelope" || bad "V6 sarif envelope"

echo "== S6 check (4-stage) =="
t C1 any 240s cg check python/codeguardian/version.py --fast
t C2 any 900s cg check --fast
t C3 any 240s cg check --no-daemon python/codeguardian/version.py --fast
j C4 cg check python/codeguardian/version.py --fast --json

echo "== S7 run (keyless) =="
t U1 0 40s cg run "audit probe" --target python/codeguardian/version.py --detach --json
t U2 0 120s cg run "recon probe" --recon-only --quiet
t U3 1 20s cg run "x" --no-daemon --json
t U4 3 240s cg run "auth probe" --target python/codeguardian/version.py
t U5 2 240s cg run "no target probe"
j U6 cg run "json probe" --target python/codeguardian/version.py --json
t U7 any 40s cg run "greenfield probe" --target python/codeguardian/version.py --mode greenfield --detach --json
t U8 0 40s cg run "budget probe" --target python/codeguardian/version.py --budget-usd 0.5 --detach --json
t U9 2 20s cg run "bad band" --target x --band-override nonsense --detach

echo "== S8 pause/resume/state =="
# Pin refusal checks to an explicitly TERMINAL run (S7 leaves live runs behind).
TID=$(cg state --limit 30 --json 2>/dev/null | python -c "import sys,json;r=json.load(sys.stdin).get('runs',[]);print(next((x['run_id'] for x in r if x.get('status') in ('failed','completed','stopped')),''))" 2>/dev/null)
echo "INFO  terminal run: ${TID:-none}"
t P1 2 20s cg pause run-does-not-exist --json
[ -n "$TID" ] && t P2 2 20s cg pause "$TID" --json
[ -n "$TID" ] && t P3 1 20s cg resume "$TID"
# P4's correct exit depends on whether a paused/interrupted run exists right now.
PAUSED=$(cg state --limit 30 --json 2>/dev/null | python -c "import sys,json;r=json.load(sys.stdin).get('runs',[]);print(sum(1 for x in r if x.get('status') in ('paused','interrupted')))" 2>/dev/null)
if [ "${PAUSED:-0}" -gt 0 ]; then t P4 0 20s cg resume; else t P4 1 20s cg resume; fi
[ -n "$TID" ] && t P5 1 20s cg resume "$TID" --approve
j S1 cg state --limit 5 --json
[ -n "$TID" ] && j S2 cg state "$TID" --json
t S3 2 20s cg state run-nope --json

echo "== S9 audit =="
t A1 0 40s cg audit
[ -n "$TID" ] && t A2 0 40s cg audit "$TID"
t A3 1 40s cg audit run-nope
j A4 cg audit --json

echo "== S10 config =="
j F1 cg config show --json
j F2 cg config doctor --json
j F3 cg config get general.mode --json
t F4 2 20s cg config get no.such.key --json
t F5 any 20s cg config set general.mode legacy
t F6 0 20s cg config init
t F7 1 20s cg config set-key anthropic --key ""

echo "== S11 skill =="
j K1 cg skill list --json
j K2 cg skill list --status active --json
t K3 2 20s cg skill inspect __nope__ --json
t K4 2 20s cg skill promote __nope__ --json
t K5 2 20s cg skill retire __nope__ --json
j K6 cg skill graph --json
j K7 cg skill list --status rejected --json

echo "== S12 globals/output modes =="
t G1 0 90s cg --repo /tmp recon --quiet
t G2 0 120s cg recon --quiet --no-daemon
t G3 2 15s cg verify --target --skip-tests
t G4 2 15s cg run --json --sarif

echo "== S13 TUI presence (no launch) =="
command -v codeguardian-tui >/dev/null && echo "INFO  codeguardian-tui: installed" || echo "INFO  codeguardian-tui: NOT installed (cg tui falls back to cargo run)"

echo; echo "== SUMMARY =="
echo "PASS=$PASS_N FAIL=$FAIL_N"
[ -n "$FAILS" ] && echo "FAILED:$FAILS" | tr '|' '\n' || echo "ALL COMMANDS GREEN"
