"""Offline experiment. Rewrite only literal records in a distx artifact stream."""

import hashlib
from io import BytesIO
import zlib

from src.sync import OFFSET, SIZE, read_exact


def candidates(old, data, pos, shift):
	# Try the same position and the displacement of the last match. Sample
	# nearby anchors to recover after an insertion or deletion inside a chunk.
	yield pos
	if shift:
		yield pos + shift
	for i in range(0, len(data) - 15, max(1, len(data) // 6)):
		key = data[i:i + 16]
		at = pos + i
		if old.startswith(key, at) or (at + shift >= 0 and old.startswith(key, at + shift)):
			continue
		found = old.find(key, max(0, at - 16384), at + 16384)
		if found >= 0:
			yield found - i
			break


def difference(data, base, decode=False):
	# Fixed-width little-endian subtraction turns repeated address changes
	# into compressible runs. Addition modulo the same width reverses it.
	a = int.from_bytes(data, 'little')
	b = int.from_bytes(base, 'little')
	value = a + b if decode else a - b
	mask = (1 << (8 * len(data))) - 1
	return (value & mask).to_bytes(len(data), 'little')


def encode_patch(stream, target, old, digest, level):
	if hashlib.sha256(old).hexdigest() != digest:
		return stream
	out = BytesIO()
	pos = shift = 0
	while pos < len(target):
		length, = SIZE.unpack(read_exact(stream, SIZE.size))
		if not 0 < abs(length) <= len(target) - pos:
			raise ValueError('invalid input block')
		out.write(SIZE.pack(length))
		if length < 0:
			ref = read_exact(stream, OFFSET.size)
			shift = OFFSET.unpack(ref)[0] - pos
			out.write(ref)
		else:
			n, = SIZE.unpack(read_exact(stream, SIZE.size))
			best = read_exact(stream, n)
			data = target[pos:pos + length]
			for offset in candidates(old, data, pos, shift):
				if offset < 0 or offset + length > len(old):
					continue
				delta = difference(data, old[offset:offset + length])
				patch = zlib.compress(delta, level)
				if OFFSET.size + len(patch) < len(best):
					best = OFFSET.pack(offset) + patch
					shift = offset - pos
			# A negative payload length marks an offset plus compressed differences.
			out.write(SIZE.pack(-len(best) if len(best) < n else n))
			out.write(best)
		pos += abs(length)
	out.write(stream.read())  # Preserve the original output checksum.
	out.seek(0)
	return out


def expand_patch(stream, basis, size):
	# Restore ordinary literal records for the normal checked receiver.
	out = BytesIO()
	while size:
		length, = SIZE.unpack(read_exact(stream, SIZE.size))
		if not 0 < abs(length) <= size:
			raise ValueError('invalid patch block')
		out.write(SIZE.pack(length))
		if length < 0:
			out.write(read_exact(stream, OFFSET.size))
		else:
			n, = SIZE.unpack(read_exact(stream, SIZE.size))
			payload = read_exact(stream, abs(n))
			if n < 0:
				basis.seek(OFFSET.unpack_from(payload)[0])
				delta = zlib.decompress(payload[OFFSET.size:])
				if len(delta) != length:
					raise ValueError('invalid patch size')
				payload = difference(delta, read_exact(basis, length), decode=True)
			out.write(SIZE.pack(len(payload)))
			out.write(payload)
		size -= abs(length)
	out.write(stream.read())
	out.seek(0)
	return out
