#!/bin/sh
set -eu

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
root="$tmp/my project"
mkdir -p "$root/.git" "$root/build" "$root/src/target" "$root/src/empty"
touch "$root/.distx-slots-abc" "$root/.distx-rotation-abc"
touch "$root/.git/config" "$root/build/generated.c" "$root/src/target/cache"
touch "$root/.gitignore" "$root/src/test.o"
printf abc > "$root/src/file name.rs"
dd if=/dev/zero of="$root/test.c" bs=1024 count=129 2>/dev/null
printf '#!/bin/sh\n' > "$root/configure"
chmod +x "$root/configure"
cp ./distx "$root/program"
ln -s .. "$root/src/loop"
mkfifo "$root/pipe"

empty=af1349b9f5f9a1a6a0404dea36dcc9499bcb25c9adc112b7cc9a93cae41f3262
script=bc1f407a11c9377c8b9b13f956b279c8462775105eb958fc9ae3c40de87cc96e
abc=6437b3ac38465133ffb63b75273a8db548c558465d79db03fd359c6cd5bd9d85
zeros=fc02ba2ff4f9ca8c129bff54c7ecde56bcc5c610ac5072932b2e067e53b62775
if ./distx --help | grep -q SHA-256; then
	hash() {
		python3 -c 'import hashlib,sys; print(hashlib.sha256(sys.stdin.buffer.read()).hexdigest())'
	}
	empty=$(hash </dev/null)
	script=$(hash < "$root/configure")
	abc=$(hash < "$root/src/file name.rs")
	zeros=$(hash < "$root/test.c")
fi
printf '%s  %s\n' "$empty" .gitignore "$script" configure \
	"$abc" 'src/file name.rs' "$zeros" test.c > "$tmp/expected"
for directory in "$root" "$root/"; do
	./distx sync --dry-run --adapters "$directory" > "$tmp/actual"
	diff -u "$tmp/expected" "$tmp/actual"
done

./distx sync --dry-run --adapters --verbose "$root" > "$tmp/actual" 2> "$tmp/reasons"
cmp "$tmp/expected" "$tmp/actual"
grep -q 'Skipped "build" (assumed generated' "$tmp/reasons"
grep -q 'Skipped "src/test.o" (assumed generated' "$tmp/reasons"
grep -q 'Skipped "program" (untracked executable' "$tmp/reasons"

for invalid in "$root/missing" "$root/test.c"; do
	if ./distx sync --dry-run "$invalid" 2>/dev/null; then
		echo "Unexpected success for $invalid" >&2
		exit 1
	fi
done

# Filter before opening files. Match from a worktree subdirectory,
# preserve tracked files, and keep a Git failure from exposing ignored paths.
project="$tmp/git project"
mkdir -p "$project/sub"
git init -q "$project"
printf '*.cache\n' > "$project/.gitignore"
touch "$project/sub/tracked.cache" "$project/sub/private file.cache"
git -C "$project" add -f sub/tracked.cache
chmod 000 "$project/sub/private file.cache"
printf '%s  tracked.cache\n' "$empty" > "$tmp/expected"
./distx sync --dry-run "$project/sub/" > "$tmp/actual"
cmp "$tmp/expected" "$tmp/actual"
# A project's index outranks guesses about directory names and binary formats.
mkdir -p "$project/sub/build" "$project/sub/target" "$project/sub/vendor"
touch "$project/sub/build/options.mk" "$project/sub/target/board.c" "$project/sub/vendor/libfoo.a"
cp ./distx "$project/sub/generator"
git -C "$project" add -f sub/build sub/target sub/vendor sub/generator
touch "$project/sub/target/cache" "$project/sub/.env"
git -C "$project" add -f sub/.env
./distx sync --dry-run --adapters "$project/sub" | cut -c67- > "$tmp/actual"
printf '%s\n' build/options.mk generator target/board.c tracked.cache vendor/libfoo.a > "$tmp/expected"
cmp "$tmp/expected" "$tmp/actual"
mkdir "$tmp/bin"
printf '#!/bin/sh\nexit 128\n' > "$tmp/bin/git"
chmod +x "$tmp/bin/git"
if PATH="$tmp/bin:$PATH" ./distx sync --dry-run "$project/sub" > "$tmp/actual" 2>"$tmp/error"; then
	exit 1
fi
grep -q 'cannot check ignored files' "$tmp/error"
test ! -s "$tmp/actual"

# A directory can become a symlink between enumeration and hashing.
mkdir -p "$project/changed/nested"
echo input > "$project/changed/nested/file"
export REAL_GIT="$(command -v git)"
cat > "$tmp/bin/git" <<'SH'
#!/bin/sh
set -eu
if [ "$3" = check-ignore ]; then
	mv "$2/changed" "$2/moved"
	ln -s moved "$2/changed"
fi
exec "$REAL_GIT" "$@"
SH
if PATH="$tmp/bin:$PATH" ./distx sync --dry-run --include changed "$project" >"$tmp/actual" 2>"$tmp/error"; then
	exit 1
fi
grep -q 'changed/nested/file' "$tmp/error"
test ! -s "$tmp/actual"

# Offline replay counts one 12-byte reference, an 11-byte literal and a checksum.
dd if=/dev/zero of="$tmp/old file" bs=8192 count=1 2>/dev/null
(cat "$tmp/old file"; printf abc) > "$tmp/new file"
BEFORE="$tmp/old file" AFTER="$tmp/new file" RUNS=2 DISTX_COMPRESS=0 \
	python3 -B benchmarks/benchmark_delta.py > "$tmp/result"
grep -Eq '^Delta transfer +55 bytes' "$tmp/result"
grep -Eq '^Reused locally +8,192 of 8,195 bytes' "$tmp/result"
# With zero-filled input the cuts land at each cap. Each extra reference costs 12 bytes.
BEFORE="$tmp/old file" AFTER="$tmp/new file" RUNS=2 DISTX_COMPRESS=0 \
	python3 -B benchmarks/benchmark_delta.py --compare-sizes > "$tmp/result"
awk '$1 ~ /^[1248]$/ {print $1, $2, $4, $5}' "$tmp/result" > "$tmp/sizes"
printf '1 8 139 8,192\n2 4 91 8,192\n4 2 67 8,192\n8 1 55 8,192\n' | cmp - "$tmp/sizes"
BEFORE="$tmp/new file" AFTER="$tmp/new file" RUNS=1 python3 -B benchmarks/benchmark_delta.py > "$tmp/result"
grep -Eq '^Delta transfer +0 bytes' "$tmp/result"

python3 -B - <<'PY'
from io import BufferedWriter, BytesIO
from random import Random
from tempfile import TemporaryDirectory, TemporaryFile
from types import SimpleNamespace
from pathlib import Path
import json
import os
from unittest.mock import patch
import zlib

from benchmarks.benchmark_delta import replay
from src import artifacts, outputs, transfer

# Invalid references or a mismatched digest must discard the entire staged batch.
here = Path.cwd()
with TemporaryDirectory() as folder:
	os.chdir(folder)
	try:
		for origin in ('missing', 'second', 'first'):
			wire = BytesIO()
			wire.write(b'["file","first",3,true]\n')
			transfer.send_blocks(BytesIO(b'abc'), wire, 3, False, verify=True)
			wire.write(json.dumps(['copy', 'second', 3, True, origin, '0'*64]).encode() + b'\n')
			wire.seek(0)
			try:
				artifacts.receive_outputs(SimpleNamespace(stdout=wire), set(), False, {}, None,
					None, False, None, SimpleNamespace(inputs={}))
			except SystemExit as e:
				assert str(e) == ('distx: duplicate output checksum mismatch' if origin == 'first'
					else 'distx: unknown duplicate output source'), e
			else:
				raise AssertionError('invalid copy accepted')
			assert not list(Path.cwd().iterdir())
	finally:
		os.chdir(here)

# Simulate a worker whose timer wakes every 20 ms. Keep the long-run rate
# across writes, without accumulating credit during a one-second stall.
clock = 10.0
def coarse_sleep(delay):
	global clock
	assert 0 < delay <= 0.020
	clock += 0.020

with patch.object(outputs, 'perf_counter', lambda: clock), patch.object(outputs, 'sleep', coarse_sleep):
	stream = BytesIO()
	writer = outputs.PacedWriter(stream, 192)
	block = Random(3).randbytes(96 * 1024)
	writer.write(block)
	writer.write(block)
	assert abs(clock - 11.0) < 0.021
	clock += 1
	start = clock
	writer.write(block + b'tail')
	assert abs(clock - start - 0.5) < 0.021
	assert stream.getvalue() == block * 3 + b'tail'

# Either endpoint may lack the optional standard-library Zstandard codec.
assert transfer.compression_mode(None) is None
assert transfer.compression_mode('zlib') == 'zlib'
with patch.object(transfer, 'zstd', None):
	assert transfer.compression_mode('zstd') == 'zlib'
data = Random(1).randbytes(100000) * 11 + b'tail'
sizes = {}
for codec in (None, 'zlib', transfer.compression_mode('zstd')):
	wire, result = BytesIO(), BytesIO()
	sizes[codec] = transfer.send_blocks(BytesIO(data), wire, len(data), codec, verify=True)
	wire.seek(0)
	counts = transfer.receive_blocks(wire, result, len(data), verify=True, codec=codec)
	assert counts == (sizes[codec], 0, 0) and result.getvalue() == data and not wire.read()

if transfer.zstd is not None:
	assert sizes['zstd'] < sizes['zlib'] // 2
	frame = transfer.zstd.compress(bytes(4096))
	for payload, length in ((frame[:-1], 4096), (frame + b'x', 4096), (frame, 4095),
			(frame, 4097), (b'not a frame', 4096)):
		wire = BytesIO(transfer.SIZE.pack(len(payload)) + payload)
		try:
			transfer.receive_blocks(wire, BytesIO(), length, codec='zstd')
		except SystemExit as exc:
			assert 'invalid compressed block' in str(exc)
		else:
			raise AssertionError('invalid Zstandard frame accepted')

# A large stdout buffer must release compressed records before the worker
# finishes encoding. The checksum and wire format must stay byte-identical.
data = Random(2).randbytes(16384) * 16
expected = BytesIO()
size = transfer.send_blocks(BytesIO(data), expected, len(data), True, verify=True)
assert size < 131072
for timings in (None, dict(chunks=0, compression=0)):
	wire = BytesIO()
	with BufferedWriter(wire, buffer_size=131072) as output:
		sent = transfer.send_blocks(BytesIO(data), output, len(data), True, verify=True,
			timings=timings, flush_interval=8192)
		assert 0 < wire.tell() < sent == size
		output.flush()
		assert wire.getvalue() == expected.getvalue()

# Sparse changes benefit from patches. Unrelated input must keep the smaller literal.
rng = Random(1)
old = rng.randbytes(32768)
with TemporaryFile() as basis:
	basis.write(old)
	for target in (old[:77] + b'xyz' + old[80:], old[2000:], rng.randbytes(len(old)), old, b''):
		current = replay(basis, target, False, True)[0][0]
		for level in (1, 6):
			patched = replay(basis, target, False, True, level)[0][0]
			assert patched <= current
			if target.startswith(old[:77]) and target != old:
				assert patched < current

# A stale worker copy must never be used for patches.
assert transfer.verified_basis(BytesIO(b'stale'), [5, False, '0' * 64]) is None

# Reject malformed patch records before accepting a reconstructed output.
with TemporaryFile() as basis:
	basis.write(old)
	basis.flush()
	for offset, delta, error in (
		(len(old), bytes(128), 'invalid patch reference'),
		(0, bytes(129), 'invalid compressed block'),
		(0, bytes(128), 'checksum mismatch'),
	):
		payload = transfer.OFFSET.pack(offset) + zlib.compress(delta)
		wire = transfer.SIZE.pack(128) + transfer.SIZE.pack(-len(payload)) + payload + bytes(32)
		try:
			transfer.receive_blocks(BytesIO(wire), BytesIO(), 128, basis, verify=True)
		except SystemExit as exc:
			assert error in str(exc)
		else:
			raise AssertionError('invalid patch accepted')
PY
