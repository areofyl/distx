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
import hashlib, os, sys
from pathlib import Path
from io import BytesIO
from src.cas import Inputs
from src.storage import ObjectStore, object_pool, manage, private_dir, usage, workspaces
from src.transfer import BLOCK, SIZE
root = Path(sys.argv[1]) / 'accounting'
root.mkdir()
(root / 'one').write_bytes(b'a' * 65536)
os.link(root / 'one', root / 'two')
assert usage(root) == (root.stat().st_blocks + (root / 'one').stat().st_blocks) * 512
# A corrupt upload must never enter the cache, with either scan algorithm.
for prefix in ('', 'b3-'):
	stage = root / ('stage' + prefix)
	stage.mkdir()
	files = {'input': [prefix + '0' * 64, 0, 4]}
	request = Inputs(root, stage, files, ['input'])
	wire = SIZE.pack(4) + b'data' + (bytes(32) if prefix else b'') + b'!'
	try:
		request.receive(BytesIO(wire), None, False)
	except SystemExit as error:
		assert 'input checksum mismatch' in str(error)
	else:
		raise AssertionError('accepted corrupt input')
	assert not list(ObjectStore(root / 'objects').entries())

# Both workers see a miss before either transfer completes. Publication
# must converge on one object while each build gets a separate file.
base = workspaces()
legacy = private_dir(base / ('c' * 64))
private_dir(legacy / 'tree')
(legacy / 'lock').touch()
old_address = hashlib.sha256(b'previous').hexdigest()
old = private_dir(legacy / 'objects') / old_address
old.write_bytes(b'previous')
payload = os.urandom(400 * 1024)
address = hashlib.sha256(payload).hexdigest()
files = {'dep': [address, 0, len(payload)]}
requests = []
for key in ('a' * 64, 'b' * 64):
	project = private_dir(base / key)
	private_dir(project / 'tree')
	(project / 'lock').touch()
	stage = private_dir(project / 'stage')
	# The second publisher has a fresh tree and a staged pin directory.
	fresh = private_dir(stage / 'tree') if requests else None
	request = Inputs(project, stage, files, ['dep'], fresh)
	assert request.uploads == ['dep']
	requests.append(request)
wire = b''.join(SIZE.pack(len(block)) + block for block in
	(payload[i:i + BLOCK] for i in range(0, len(payload), BLOCK))) + b'!'
for request in requests:
	request.receive(BytesIO(wire), None, False)
	first = request.targets['dep']
	assert first.read_bytes() == payload
	first.unlink()
pool = ObjectStore(base / 'objects')
for request in requests:
	assert request.pins.path(address).samefile(pool.path(address))
	assert list(request.pins.entries()) == [request.pins.path(address)]
# Both digest formats shard on content, never on the b3- prefix.
assert pool.path('b3-' + address).parent.name == address[:2]
assert requests[0].pins.path(address).parent.name == address[:2]
assert requests[0].targets['dep'].parent.name == address[:2]
# Simulate a prior release with an already initialized flat index.
flat = base / 'objects' / address
pool.path(address).rename(flat)
(base / 'objects' / '.lock').write_bytes(b'1')
with object_pool(base) as upgraded:
	assert upgraded.path(address).samefile(requests[0].pins.path(address))
assert not flat.exists()
unsafe = private_dir(root / 'unsafe')
(unsafe / address[:2]).symlink_to(base)
try:
	ObjectStore(unsafe).path(address)
except SystemExit as error:
	assert 'unsafe workspace directory' in str(error)
else:
	raise AssertionError('accepted a symlink as a cache shard')
# Upgrading the worker should make existing cache entries available too.
assert old.samefile(pool.path(old_address))
manage('remove', legacy.name, True)
assert not pool.path(old_address).exists()
rows, total, _ = manage('list', None, False)
assert len(rows) == 2
assert total == sum(row[1] for row in rows) - pool.path(address).stat().st_blocks * 512
# Previewing a prune must retain all blocks still owned by the kept checkout.
rows, remaining, _ = manage('prune', 0, False, keep='b' * 64)
assert remaining == usage(base / ('b' * 64))
# Releasing one checkout cannot invalidate the other checkout's reference.
manage('remove', 'a' * 64, True)
assert pool.path(address).samefile(requests[1].pins.path(address))
manage('prune', 0, True)
assert not pool.path(address).exists()

# A bad shared object must be repaired on first use without retaining
# the bad inode or scratch files in the new pin directory.
project = private_dir(root / 'corrupt')
stage = private_dir(project / 'stage')
with object_pool(root) as pool:
	pool.path(address).write_bytes(b'x' * len(payload))
with pool.path(address).open('rb') as bad:
	request = Inputs(project, stage, files, ['dep'], private_dir(stage / 'tree'))
	assert request.uploads == ['dep']
	request.receive(BytesIO(wire), None, False)
	assert bad.read() == b'x' * len(payload)
assert request.pins.path(address).samefile(pool.path(address))
assert pool.path(address).read_bytes() == payload
assert list(request.pins.path(address).parent.iterdir()) == [request.pins.path(address)]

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
# Corrupted or substituted objects trigger a fresh upload before execution.
set -- "$base/$id/objects/"*/*
test "$#" -eq 1 && test -f "$1"
object=$1
restore() {
	"$distx" run --verbose --host test-host --sync cat input </dev/null > "$tmp/restored" 2>"$tmp/log"
	cmp input "$tmp/restored"
	grep -q '1 sent' "$tmp/log"
	test ! -L "$object"
}
printf X | dd of="$object" bs=1 conv=notrunc 2>/dev/null
echo damaged > "$base/$id/tree/input"
restore
mv "$object" "$tmp/saved"
ln -s "$tmp/saved" "$object"
echo damaged > "$base/$id/tree/input"
restore
cmp "$tmp/saved" "$object"
unlink "$tmp/saved"
# Repeated edits should not retain every version forever.
for text in second third fourth; do
	echo "$text" > input
	restore
done
set -- "$base/$id/objects/"*/*
test "$#" -eq 2
if "$distx" workspace remove test-host ../worker --apply 2>/dev/null; then exit 1; fi
"$distx" workspace remove test-host "$id" > "$tmp/preview"
grep -q would-remove "$tmp/preview"
test -d "$base/$id/tree"
# Never follow a link in place of a workspace or an output.
ln -s "$tmp" "$base/$(printf '%064d' 1)"
echo safe > "$WORKER/keep"
cd "$tmp/second"
# A checkout with a different name and mode reuses the first project's bytes.
cp "$tmp/first project/input" renamed
chmod +x renamed
"$distx" run --verbose --sync --host test-host sh -ec 'test -x renamed; echo changed > renamed' \
	</dev/null 2>"$tmp/log"
grep -q '0 sent, 0 unchanged, 0 removed, 1 reused by content' "$tmp/log"
cmp renamed "$base/$id/tree/input"
test ! -x "$base/$id/tree/input"
"$distx" run --verbose --sync --host test-host cat renamed </dev/null >"$tmp/result" 2>"$tmp/log"
cmp renamed "$tmp/result"
grep -q '0 sent' "$tmp/log"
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
set -- "$base/objects/"*/*
test "$#" -eq 2
"$distx" workspace list test-host > "$tmp/list"
if grep -q second "$tmp/list"; then exit 1; fi
"$distx" workspace remove test-host "$id" --apply > "$tmp/result"
grep -q removed "$tmp/result"
test ! -e "$base/$id"
test ! -e "$1"
test ! -e "$2"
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
