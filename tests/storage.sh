#!/bin/sh
set -eu
distx=$PWD/distx
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
export HOME="$tmp/client" WORKER="$tmp/worker" PATH="$tmp/bin:$PATH"
mkdir "$HOME" "$WORKER" "$tmp/bin" "$tmp/first project" "$tmp/second"
cat > "$tmp/bin/ssh" <<'EOF'
#!/bin/sh
set -eu
test "$1" = -T && test "$2" = -- && test "$3" = test-host || exit 1
export HOME="$WORKER"
cd "$HOME"
exec sh -c "$4"
EOF
chmod +x "$tmp/bin/ssh"
python3 -B - "$tmp" <<'PY'
import os, sys
from pathlib import Path
from src.storage import usage
root = Path(sys.argv[1]) / 'accounting'
root.mkdir()
(root / 'one').write_bytes(b'a' * 65536)
os.link(root / 'one', root / 'two')
assert usage(root) == (root.stat().st_blocks + (root / 'one').stat().st_blocks) * 512
PY
cd "$tmp/first project"
echo data > input
"$distx" run --host test-host --sync sh -c 'ln -s "$HOME" outside' </dev/null
"$distx" workspace list test-host > "$tmp/list"
id=$(awk '/first project/ {print $1}' "$tmp/list")
test "${#id}" -eq 64
base=$WORKER/.distx/workspaces
test -d "$base/$id/tree"
grep -q input "$base/$id/manifest.json"
if "$distx" workspace remove test-host ../worker --apply 2>/dev/null; then exit 1; fi
"$distx" workspace remove test-host "$id" > "$tmp/preview"
grep -q would-remove "$tmp/preview"
test -d "$base/$id/tree"
# Never follow a link in place of a workspace or an output.
ln -s "$tmp" "$base/$(printf '%064d' 1)"
echo safe > "$WORKER/keep"
cd "$tmp/second"
echo second > input
"$distx" run --sync --host test-host true </dev/null
python3 - "$distx" "$base/$id/lock" "$id" <<'PY'
import fcntl
import subprocess
import sys
with open(sys.argv[2]) as lock:
	fcntl.flock(lock, fcntl.LOCK_EX)
	for options in (['remove', 'test-host', sys.argv[3]], ['prune', 'test-host', '--max-mib', '0']):
		result = subprocess.run([sys.argv[1], 'workspace', *options, '--apply'], capture_output=True)
		assert result.returncode and b'busy' in result.stdout, result
PY
test -e "$base/$id/tree/input"
"$distx" workspace list test-host > "$tmp/list"
if grep -q second "$tmp/list"; then exit 1; fi
"$distx" workspace remove test-host "$id" --apply > "$tmp/result"
grep -q removed "$tmp/result"
test ! -e "$base/$id"
test -e "$WORKER/keep"
test -e "$tmp/first project/input"
test -L "$base/$(printf '%064d' 1)"

# A persistent limit is opt-in and can only evict idle trees. Leave a
# workspace larger than the budget alone until another project builds.
"$distx" workspace limit test-host 1 > "$tmp/preview"
test ! -e "$base/limit.json"
"$distx" workspace limit test-host 1 --apply > "$tmp/result"
grep -q 'enabled at 1 MiB' "$tmp/result"
cd "$tmp/first project"
"$distx" run --sync --host test-host sh -c 'dd if=/dev/zero of=big bs=65536 count=20 2>/dev/null' \
	</dev/null 2> "$tmp/log"
grep -q 'exceed the cache budget' "$tmp/log"
test -e "$base/$id/tree/big"
cd "$tmp/second"
"$distx" run --sync --host test-host true </dev/null
test ! -e "$base/$id"
"$distx" workspace limit test-host off --apply > "$tmp/result"
test ! -e "$base/limit.json"
grep -q 'cleanup off' "$tmp/result"
