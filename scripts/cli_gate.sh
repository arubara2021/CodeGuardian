#!/usr/bin/env bash
# CodeGuardian CLI fix-closure gate. Run from anywhere: bash scripts/cli_gate.sh
set -u
REPO="${CODEGUARDIAN_REPO:-/mnt/c/Users/arun0/Videos/CodeGuardian}"
cd "$REPO" || { echo "FATAL: repo not found at $REPO"; exit 1; }
if [ ! -f rust/Cargo.toml ] || [ ! -d python/codeguardian/cli ]; then
  echo "FATAL: $REPO is not the repo root"; exit 1
fi
echo "repo: $(pwd)"
R=$(mktemp)
ok()  { echo "PASS: $1" | tee -a "$R"; }
bad() { echo "FAIL: $1" | tee -a "$R"; }

echo "=== 1. Static + unit regression ==="
python -c "import websockets" 2>/dev/null || python -m pip install "websockets>=12"
cargo test --manifest-path rust/Cargo.toml -p codeguardian-cli -p codeguardian-kernel \
  -p codeguardian-blast -p codeguardian-audit >/tmp/gate_cargo.txt 2>&1 \
  && ok "cargo tests (cli/kernel/blast/audit)" || { bad "cargo tests"; tail -30 /tmp/gate_cargo.txt; }
PYTHONPATH=python python -m pytest tests/unit/cli tests/integration/test_ui_daemon.py \
  tests/unit/core tests/contracts -q >/tmp/gate_pytest.txt 2>&1 \
  && ok "pytest (cli + ui_daemon + core + contracts)" || { bad "pytest"; tail -30 /tmp/gate_pytest.txt; }
python -m ruff check python/codeguardian/cli tests/unit/cli tests/integration/test_ui_daemon.py \
  && ok "ruff" || bad "ruff"

echo "=== 2. Rebuild + reload (B10) ==="
cargo install --path rust/crates/codeguardian-cli --force --locked >/tmp/gate_install.txt 2>&1 \
  && ok "cg reinstalled (--locked)" || { bad "cargo install"; tail -10 /tmp/gate_install.txt; }
cg daemon restart >/dev/null 2>&1 && ok "daemon reloaded (Box 7 wiring)" || bad "daemon restart"

echo "=== 3. Behavior battery (keyless probes: zero API spend) ==="
cg run "gate probe" --no-daemon --json 2>&1 | grep -q "no-daemon is active" \
  && ok "B1 flags honored" || bad "B1"
cg verify --target python/codeguardian/version.py --skip-tests >/dev/null 2>&1
rc=$?; [ $rc -ne 2 ] && ok "B2 --target accepted (rc=$rc)" || bad "B2"
out=$(cg resume --json 2>&1); rc=$?
if [ $rc -eq 0 ]; then ok "B3 resume ack exit 0"
elif echo "$out" | grep -q "no paused or interrupted"; then ok "B13 resume refuses terminal default"
else bad "resume rc=$rc"; fi
t0=$(date +%s)
timeout 15s cg run "gate detach" --target python/codeguardian/version.py --detach --json \
  >/tmp/gate_detach.txt 2>&1; rc=$?
t1=$(date +%s)
{ [ $rc -eq 0 ] && [ $((t1-t0)) -le 10 ] && grep -q '"run_id"' /tmp/gate_detach.txt; } \
  && ok "B4 detach immediate rc=0" || bad "B4 rc=$rc"
timeout 60s cg run "gate recon" --recon-only --quiet >/tmp/gate_recon.txt 2>&1; rc=$?
{ [ $rc -eq 0 ] && grep -q "files=" /tmp/gate_recon.txt; } && ok "B5 recon-only local" || bad "B5"
cg skill inspect __nonexistent__ --json >/dev/null 2>&1
[ $? -eq 2 ] && ok "B6 domain exit 2" || bad "B6"
timeout 150s cg run "gate isolation" --target python/codeguardian/version.py --json 2>/dev/null \
| python -c "import sys,json;t=sys.stdin.read();d=json.loads(t[t.index('{'):]);assert d['run_id']==d['projection']['run_id']" \
&& ok "B15 projection isolation" || bad "B15"
timeout 150s cg run "gate no-target probe" >/tmp/gate_notarget.txt 2>&1; rc=$?
{ [ $rc -eq 2 ] && grep -q "did not resolve" /tmp/gate_notarget.txt; } \
  && ok "B16 fail-closed target" || bad "B16 rc=$rc"

echo; echo "=== SUMMARY ==="
echo "passed: $(grep -c '^PASS' "$R")"
grep '^FAIL' "$R" || echo "ALL GREEN — ready to commit and close."
rm -f "$R"
