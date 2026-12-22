#!/bin/sh
set -eu

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
export HOME="$tmp"
mkdir -p "$HOME/.local/lib/distx"

python3 -B - <<'PY'
from io import BytesIO
from pathlib import Path
from random import Random
from shutil import copyfile
from tempfile import TemporaryFile
from unittest.mock import patch

from src import transfer

assert transfer.chunk_end is transfer.python_chunk_end
assert transfer.patch_difference is transfer.python_patch_difference
library = Path.home() / '.local/lib/distx/chunks.so'
library.write_bytes(b'invalid')
assert transfer.load_native() == (transfer.python_chunk_end, transfer.python_patch_difference)
copyfile('build/chunks.so', library)
native, difference = transfer.load_native()
assert native is not transfer.python_chunk_end
assert difference is not transfer.python_patch_difference

rng = Random(42)
for power in range(10, 21):
	limit = 1 << power
	data = rng.randbytes(limit + 64)
	for end in (0, 1, limit // 8 - 1, limit // 8, limit // 2, limit - 1, limit, len(data)):
		assert native(data[:end], limit) == transfer.python_chunk_end(data[:end], limit)
	assert native(bytes(limit), limit) == limit

# Compare the whole sequence across input buffer refills and a short tail.
for data in (rng.randbytes(300000), b'\x01' * 65537, bytes(range(256)) * 800):
	expected = list(transfer.chunks(BytesIO(data), len(data), 8192))
	with patch.object(transfer, 'chunk_end', native):
		assert list(transfer.chunks(BytesIO(data), len(data), 8192)) == expected

# Compare both directions with Python, including carry chains, partial
# words, embedded NULs and the maximum artifact block.
for size in (*range(17), 127, 128, 8191, 8192, 65539, 1 << 20):
	for data, base in ((bytes(size), b'\x01' + bytes(size - 1) if size else b''),
			(b'\xff' * size, bytes(size)), (rng.randbytes(size), rng.randbytes(size))):
		delta = difference(data, base)
		assert delta == transfer.python_patch_difference(data, base)
		assert difference(delta, base, decode=True) == data
		assert transfer.python_patch_difference(delta, base, decode=True) == data
try:
	difference(b'longer', b'short')
except ValueError:
	pass
else:
	raise AssertionError('native patch accepted a short basis')

# A mixed pair of workers must agree on the wire format in both directions.
old = rng.randbytes(128 * 1024)
target = old[:17] + b'change' + old[23:]
with TemporaryFile() as basis:
	basis.write(old)
	basis.seek(0)
	signatures = []
	digest = transfer.fingerprint(basis, signatures, len(old))
	local = [len(old), False, digest, signatures]
	wires = []
	for encode, decode in ((difference, transfer.python_patch_difference),
			(transfer.python_patch_difference, difference)):
		wire, result = BytesIO(), BytesIO()
		with patch.object(transfer, 'patch_difference', encode):
			transfer.send_blocks(BytesIO(target), wire, len(target), True, local,
				verify=True, previous=old)
		wires.append(wire.getvalue())
		wire.seek(0)
		with patch.object(transfer, 'patch_difference', decode):
			_, _, patched = transfer.receive_blocks(wire, result, len(target), basis, verify=True)
		assert patched > 0 and result.getvalue() == target
	assert wires[0] == wires[1]
PY
