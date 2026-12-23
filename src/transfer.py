"""Block framing, chunk matching and patch encoding shared by both peers."""
import hashlib
import os
import re
import struct
import sys
from time import perf_counter
import zlib

try:
	from compression import zstd
except ImportError:
	zstd = None

SIZE = struct.Struct('!i')
BLOCK = 65536
ZSTD_WINDOW_LOG = 20
ZSTD_BLOCK = 1 << ZSTD_WINDOW_LOG
CACHE_SLOTS = 8
PATCH_BUDGET = 32 * 1024 * 1024

def compression_mode(requested):
	if not requested:
		return None
	return 'zstd' if requested == 'zstd' and zstd is not None else 'zlib'

# Only wrap the artifact stream when profiling. A pipe can block while the
# other end works, so count its I/O separately from chunk processing.
class TimedStream:
	def __init__(self, stream):
		self.stream = stream
		self.elapsed = 0

	def read(self, size):
		start = perf_counter()
		data = self.stream.read(size)
		self.elapsed += perf_counter() - start
		return data

	def write(self, data):
		start = perf_counter()
		self.stream.write(data)
		self.elapsed += perf_counter() - start

	def flush(self):
		start = perf_counter()
		self.stream.flush()
		self.elapsed += perf_counter() - start

def read_exact(stream, size):
	data = stream.read(size)
	if len(data) != size:
		sys.exit('distx: truncated transfer')
	return data

# Scan candidate bytes in C, then test a 32-byte content window only at
# those positions. A looser condition after the midpoint limits long chunks.
CANDIDATE = re.compile(b'[' + bytes(range(1, 256, 16)) + b']')
OFFSET = struct.Struct('!Q')

def artifact_block(size):
	# Power-of-two caps keep signatures bounded as binaries grow.
	return 1 << min(20, max(13, (size // 2048).bit_length()))

def python_chunk_end(data, limit):
	for candidate in CANDIDATE.finditer(data, limit // 8 - 1, limit):
		end = candidate.end()
		mask = limit // (16 if end < limit // 2 else 128) - 1
		if not zlib.crc32(data[end-32:end]) & mask:
			return end
	return min(len(data), limit)

def chunks(stream, size, limit):
	buffer = b''
	while size or buffer:
		if len(buffer) < limit and size:
			n = min(size, max(BLOCK, limit))
			buffer += read_exact(stream, n)
			size -= n
		end = chunk_end(buffer, limit)
		yield buffer[:end]
		buffer = buffer[end:]

def fixed_blocks(stream, size, limit):
	while size:
		data = read_exact(stream, min(size, limit))
		size -= len(data)
		yield data

def patch_offsets(old, data, pos, shift):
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

def python_patch_difference(data, base, decode=False):
	# Fixed-width little-endian subtraction turns repeated address changes
	# into compressible runs. Addition modulo the same width reverses it.
	a = int.from_bytes(data, 'little')
	b = int.from_bytes(base, 'little')
	value = a + b if decode else a - b
	mask = (1 << (8 * len(data))) - 1
	return (value & mask).to_bytes(len(data), 'little')

def native_library():
	# Never search the project or the current directory for native code.
	path = os.path.expanduser('~/.local/lib/distx/chunks.so')
	if not os.path.isabs(path) or not os.path.isfile(path):
		return None
	try:
		import ctypes
		return ctypes.CDLL(path)
	except (ImportError, OSError):
		return None

def load_native():
	library = native_library()
	scan = getattr(library, 'distx_chunk_end_v1', None)
	if scan is None:
		return python_chunk_end, python_patch_difference

	import ctypes
	scan.argtypes = (ctypes.c_char_p, ctypes.c_size_t, ctypes.c_size_t)
	scan.restype = ctypes.c_size_t
	def native_chunk_end(data, limit):
		return scan(data, len(data), limit)

	# Older installations only accelerate the boundary search.
	patch = getattr(library, 'distx_patch_v1', None)
	if patch is None:
		return native_chunk_end, python_patch_difference
	patch.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.POINTER(ctypes.c_char),
		ctypes.c_size_t, ctypes.c_int)
	patch.restype = None
	def native_patch_difference(data, base, decode=False):
		if len(data) != len(base):
			raise ValueError('mismatched patch and basis lengths')
		out = ctypes.create_string_buffer(len(data))
		patch(data, base, out, len(data), decode)
		return out.raw
	return native_chunk_end, native_patch_difference

chunk_end, patch_difference = load_native()

def verified_basis(stream, local):
	data = stream.read(local[0])
	if len(data) == local[0] and hashlib.sha256(data).hexdigest() == local[2]:
		return data

# A negative decoded length copies a previous chunk. For a positive decoded
# length, a negative payload length marks an offset and compressed patch.
def send_blocks(src, dest, size, compress, local=None, verify=False, timings=None,
		previous=None, patch_level=6, flush_interval=0):
	if timings is not None:
		dest = TimedStream(dest)
		compression = 0
		start = perf_counter()
	indices = {sig: pos for pos, sig in local[3]} if local else {}
	digest = hashlib.sha256() if verify else None
	sent = pos = shift = 0
	next_flush = flush_interval
	# Larger frames let Zstandard match distant repetitions in a full file.
	# Deltas keep the existing chunk boundaries and zlib patch format.
	use_zstd = compress == 'zstd' and local is None
	blocks = chunks(src, size, artifact_block(local[0])) if local else fixed_blocks(
		src, size, ZSTD_BLOCK if use_zstd else BLOCK)
	for data in blocks:
		# Let SSH transmit complete records while we encode the next batch.
		# Otherwise a small delta can sit in stdout until the final checksum.
		if flush_interval and sent >= next_flush:
			dest.flush()
			next_flush = sent + flush_interval
		if digest:
			digest.update(data)
		if local:
			offset = indices.get(hashlib.sha256(data).hexdigest())
			if offset is not None:
				dest.write(SIZE.pack(-len(data)))
				dest.write(OFFSET.pack(offset))
				sent += SIZE.size + OFFSET.size
				shift = offset - pos
				pos += len(data)
				continue
			dest.write(SIZE.pack(len(data)))
			sent += SIZE.size
		payload = data
		patched = False
		if compress and len(data) >= 128:
			if timings is not None:
				begin = perf_counter()
			payload = zstd.compress(data, level=6) if use_zstd else zlib.compress(data, 1)
			if len(payload) >= len(data):
				payload = data
			if previous is not None:
				for offset in patch_offsets(previous, data, pos, shift):
					if offset < 0 or offset + len(data) > len(previous):
						continue
					delta = patch_difference(data, previous[offset:offset + len(data)])
					patch = zlib.compress(delta, patch_level)
					if OFFSET.size + len(patch) < len(payload):
						payload = OFFSET.pack(offset) + patch
						shift = offset - pos
						patched = True
			if timings is not None:
				compression += perf_counter() - begin
		dest.write(SIZE.pack(-len(payload) if patched else len(payload)))
		dest.write(payload)
		sent += SIZE.size + len(payload)
		pos += len(data)
	if digest:
		dest.write(digest.digest())
		sent += digest.digest_size
	if timings is not None:
		timings['chunks'] += perf_counter() - start - dest.elapsed - compression
		timings['compression'] += compression
	return sent

def decompress_block(data, length, use_zstd):
	# Bound both the decoding window and the output, then require exactly
	# one complete frame. An extra byte detects expansion past the limit.
	if use_zstd:
		options = {zstd.DecompressionParameter.window_log_max: ZSTD_WINDOW_LOG}
		try:
			decoder = zstd.ZstdDecompressor(options=options)
			data = decoder.decompress(data, length + 1)
		except zstd.ZstdError:
			sys.exit('distx: invalid compressed block')
	else:
		decoder = zlib.decompressobj()
		data = decoder.decompress(data, length + 1)
	if len(data) != length or not decoder.eof or decoder.unused_data:
		sys.exit('distx: invalid compressed block')
	return data

def receive_blocks(src, dest, size, basis=None, verify=False, codec='zlib'):
	if not isinstance(size, int) or size < 0:
		sys.exit('distx: invalid transfer size')
	old_size = os.fstat(basis.fileno()).st_size if basis else 0
	use_zstd = codec == 'zstd' and basis is None
	limit = artifact_block(old_size) if basis else (ZSTD_BLOCK if use_zstd else BLOCK)
	digest = hashlib.sha256() if verify else None
	received = reused = patched = 0
	while size:
		length = min(size, limit)
		if basis:
			length, = SIZE.unpack(read_exact(src, SIZE.size))
			received += SIZE.size
			if not 0 < abs(length) <= min(size, limit):
				sys.exit('distx: invalid chunk length')
		if length < 0:
			length = -length
			offset, = OFFSET.unpack(read_exact(src, OFFSET.size))
			received += OFFSET.size
			if offset + length > old_size:
				sys.exit('distx: invalid block reference')
			basis.seek(offset)
			data = read_exact(basis, length)
			reused += length
		else:
			n, = SIZE.unpack(read_exact(src, SIZE.size))
			is_patch = n < 0
			if is_patch:
				if not basis or not verify or not OFFSET.size < -n < length:
					sys.exit('distx: invalid patch length')
				offset, = OFFSET.unpack(read_exact(src, OFFSET.size))
				if offset + length > old_size:
					sys.exit('distx: invalid patch reference')
				n = -n - OFFSET.size
				received += OFFSET.size
			if not 0 < n <= length:
				sys.exit('distx: invalid transfer length')
			data = read_exact(src, n)
			received += SIZE.size + n
			if n < length:
				data = decompress_block(data, length, use_zstd)
			if is_patch:
				basis.seek(offset)
				data = patch_difference(data, read_exact(basis, length), decode=True)
				patched += length
		if digest:
			digest.update(data)
		dest.write(data)
		size -= length
	if digest:
		if read_exact(src, digest.digest_size) != digest.digest():
			sys.exit('distx: reconstructed output checksum mismatch')
		received += digest.digest_size
	return received, reused, patched

def fingerprint(stream, signatures=None, size=0):
	digest = hashlib.sha256()
	offset = 0
	blocks = chunks(stream, size, artifact_block(size)) if signatures is not None else iter(
		lambda: stream.read(256 * 1024), b'')
	for data in blocks:
		digest.update(data)
		if signatures is not None and len(signatures) < 8192:
			signatures.append([offset, hashlib.sha256(data).hexdigest()])
			offset += len(data)
	return digest.hexdigest()
