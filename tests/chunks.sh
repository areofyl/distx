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
from unittest.mock import patch

from src import sync

assert sync.chunk_end is sync.python_chunk_end
library = Path.home() / '.local/lib/distx/chunks.so'
library.write_bytes(b'invalid')
assert sync.load_chunk_end() is sync.python_chunk_end
copyfile('build/chunks.so', library)
native = sync.load_chunk_end()
assert native is not sync.python_chunk_end

rng = Random(42)
for power in range(10, 21):
	limit = 1 << power
	data = rng.randbytes(limit + 64)
	for end in (0, 1, limit // 8 - 1, limit // 8, limit // 2, limit - 1, limit, len(data)):
		assert native(data[:end], limit) == sync.python_chunk_end(data[:end], limit)
	assert native(bytes(limit), limit) == limit

# Compare the whole sequence across input buffer refills and a short tail.
for data in (rng.randbytes(300000), b'\x01' * 65537, bytes(range(256)) * 800):
	expected = list(sync.chunks(BytesIO(data), len(data), 8192))
	with patch.object(sync, 'chunk_end', native):
		assert list(sync.chunks(BytesIO(data), len(data), 8192)) == expected
PY
