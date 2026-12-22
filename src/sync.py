"""Embedded by the Makefile. Only the receiver runs on the SSH host."""
from contextlib import nullcontext
import hashlib
import json
import os
from select import select
import shlex
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading

# Shared by the embedded SSH receiver and client.
TRANSFER = r'''
import hashlib
import os
import re
import struct
from time import perf_counter
import zlib

SIZE = struct.Struct('!i')
BLOCK = 65536
CACHE_SLOTS = 8
PATCH_BUDGET = 32 * 1024 * 1024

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

def load_chunk_end():
	# Never search the project or the current directory for native code.
	path = os.path.expanduser('~/.local/lib/distx/chunks.so')
	if os.path.isabs(path) and os.path.isfile(path):
		try:
			import ctypes
			scan = ctypes.CDLL(path).distx_chunk_end_v1
			scan.argtypes = (ctypes.c_char_p, ctypes.c_size_t, ctypes.c_size_t)
			scan.restype = ctypes.c_size_t
			return lambda data, limit: scan(data, len(data), limit)
		except (ImportError, OSError, AttributeError):
			pass
	return python_chunk_end

chunk_end = load_chunk_end()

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

def fixed_blocks(stream, size):
	while size:
		data = read_exact(stream, min(size, BLOCK))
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

def patch_difference(data, base, decode=False):
	# Fixed-width little-endian subtraction turns repeated address changes
	# into compressible runs. Addition modulo the same width reverses it.
	a = int.from_bytes(data, 'little')
	b = int.from_bytes(base, 'little')
	value = a + b if decode else a - b
	mask = (1 << (8 * len(data))) - 1
	return (value & mask).to_bytes(len(data), 'little')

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
	blocks = chunks(src, size, artifact_block(local[0])) if local else fixed_blocks(src, size)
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
			payload = zlib.compress(data, 1)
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

def receive_blocks(src, dest, size, basis=None, verify=False):
	if not isinstance(size, int) or size < 0:
		sys.exit('distx: invalid transfer size')
	old_size = os.fstat(basis.fileno()).st_size if basis else 0
	limit = artifact_block(old_size) if basis else BLOCK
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
				decoder = zlib.decompressobj()
				data = decoder.decompress(data, length + 1)
				if len(data) != length or not decoder.eof or decoder.unused_data:
					sys.exit('distx: invalid compressed block')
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
'''
exec(TRANSFER)

RECEIVER = TRANSFER + r'''
from contextlib import ExitStack
import fcntl
import selectors
import subprocess
import json
import os
from pathlib import Path
import stat
import sys
import tempfile

def private_dir(path):
	path.mkdir(mode=0o700, exist_ok=True)
	st = path.lstat()
	if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o077:
		sys.exit("distx: unsafe workspace directory " + str(path))
	return path

def remember_signatures(outputs):
	# Resolve all references against the snapshot advertised by the last
	# response before admitting new entries that could evict them.
	previous = set(signature_cache)
	for local in outputs.values():
		if local[3] is None:
			# A missing reference still permits a verified literal transfer.
			local[3] = signature_cache.get(local[2], [])
	for local in outputs.values():
		digest, chunks = local[2:]
		if chunks:
			signature_cache.pop(digest, None)
			signature_cache[digest] = chunks
			if len(signature_cache) > CACHE_SLOTS:
				del signature_cache[next(iter(signature_cache))]
	if previous != signature_cache.keys():
		return list(signature_cache)

def request(line, stack):
	global manifest_cache, last_result
	def destination(name, create=False):
		parts = name.split('/')
		if any(part in ('', '.', '..') for part in parts):
			sys.exit("distx: invalid workspace path")
		parent = root
		for part in parts[:-1]:
			parent /= part
			if create:
				parent.mkdir(exist_ok=True)
			if parent.is_symlink():
				sys.exit("distx: symlink in workspace path " + name)
		return parent / parts[-1]

	def stamp(path, dir_fd=None):
		try:
			st = os.lstat(path, dir_fd=dir_fd)
		except (FileNotFoundError, NotADirectoryError):
			return None
		if not stat.S_ISREG(st.st_mode):
			return None
		return [st.st_ino, st.st_size, st.st_ctime_ns, st.st_mtime_ns, st.st_mode]

	def matches_result(name, expected, local):
		path = destination(name)
		info = stamp(path)
		if not info or info != expected or local[:2] != [info[1], bool(info[4] & 0o111)]:
			return False
		with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as f:
			return fingerprint(f) == local[2] and stamp(path) == info

	key, files, command, output, cargo, compress, version, local_outputs, profile, reuse = json.loads(line)
	timings = dict(snapshot=0, check=0, chunks=0, compression=0) if profile else None
	if persistent and version != sys.argv[1]:
		sys.exit('distx: workspace worker changed. Disconnect and reconnect to update it.')
	if len(key) != 64 or any(c not in '0123456789abcdef' for c in key):
		sys.exit("distx: invalid workspace key")
	base = private_dir(Path.home() / '.distx')
	project = private_dir(private_dir(base / 'workspaces') / key)
	lock = os.open(project / 'lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
	fcntl.flock(lock, fcntl.LOCK_EX)
	stack.callback(os.close, lock)
	root = private_dir(project / 'tree')
	manifest = project / 'manifest.json'
	# A second session can replace this workspace while we are idle. Trust
	# the last snapshot only while the on-disk manifest is still the same.
	digest = read_exact(source, 32) if persistent else None
	old = None
	if persistent and not isinstance(files, dict):
		# Null reuses the whole list. A delta names the exact snapshot it edits.
		base_digest = digest if files is None else bytes.fromhex(files[0])
		if manifest_cache is None or manifest_cache[:3] != (key, base_digest, stamp(manifest)):
			print(json.dumps(['manifest']), flush=True)
			files = json.loads(source.readline())
		else:
			previous, old = manifest_cache[3:]
			if files is None:
				files = previous
			else:
				_, changed, deleted = files
				files = previous.copy()
				for name in deleted:
					del files[name]
				files.update(changed)
	if old is None:
		old = json.loads(manifest.read_bytes()) if manifest.exists() else {}

	# Compare both the saved content digest and the worker's current file identity.
	if profile:
		start = perf_counter()
	needed = []
	# The client walks directories in order. Pin just the current parent for
	# this validation pass, then close it before any uploads or commands.
	parent = None
	with ExitStack() as directory:
		for name, info in files.items():
			record = old.get(name)
			if not record or info != record[0]:
				needed.append(name)
				continue
			folder, _, leaf = name.rpartition('/')
			if name.startswith('/') or leaf in ('', '.', '..'):
				sys.exit("distx: invalid workspace path")
			if folder != parent:
				directory.close()
				parent = None
				path = destination(name)
				try:
					fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
				except (FileNotFoundError, NotADirectoryError, PermissionError):
					# A searchable directory need not be readable.
					if stamp(path) != record[1]:
						needed.append(name)
					continue
				directory.callback(os.close, fd)
				parent = folder
			if stamp(leaf, fd) != record[1]:
				needed.append(name)
	removed = old.keys() - files.keys()
	if profile:
		timings['validation'] = perf_counter() - start
	# Cargo reports output paths after compilation. Hint with previous names so
	# even interactive commands need no extra control messages on their stdin.
	cargo_paths = project / 'cargo-outputs.json'
	candidates = [output] if output else []
	if cargo and cargo_paths.exists():
		candidates = json.loads(cargo_paths.read_bytes())
	print(json.dumps([needed, len(removed), candidates]), flush=True)
	# An inline output map (even an empty one) also promises empty stdin.
	# With no uploads the worker can start without another client message.
	inline = local_outputs is not None
	if not inline:
		local_outputs = json.loads(source.readline())
	cache_update = remember_signatures(local_outputs) if persistent else None

	# Receive all changes before touching the previous build tree.
	with tempfile.TemporaryDirectory(dir=project) as staging:
		for index, name in enumerate(needed):
			_, executable, remaining = files[name]
			with open(Path(staging) / str(index), 'wb') as tmp:
				receive_blocks(source, tmp, remaining)
				os.fchmod(tmp.fileno(), 0o700 if executable else 0o600)
		if (needed or not inline) and source.read(1) != b'!':
			sys.exit("distx: incomplete workspace transfer")

		# Only remove paths owned by the previous manifest. Keep build outputs.
		for name in removed:
			path = destination(name)
			if stamp(path) is not None:
				path.unlink()
			for parent in path.parents:
				if parent == root:
					break
				try:
					parent.rmdir()
				except OSError:
					break

		current = {name: old[name] for name in files if name in old}
		for index, name in enumerate(needed):
			path = destination(name, True)
			os.replace(Path(staging) / str(index), path)
			current[name] = [files[name], stamp(path)]
		if needed or removed:
			saved = Path(staging) / 'manifest'
			saved.write_text(json.dumps(current))
			os.replace(saved, manifest)
	if persistent:
		manifest_cache = (key, digest, stamp(manifest), files, current)
	# Only the immediately preceding successful request can be reused. The
	# caller promises that the command and synced files cover its inputs.
	result_key = None
	if reuse and persistent and inline and output:
		result_key = (manifest_cache[:3], command, output)
		local = local_outputs.get(output)
		if (not needed and not removed and local and last_result and last_result[0] == result_key
				and matches_result(output, last_result[1], local)):
			print('READY', flush=True)
			print(json.dumps(['reused', output]))
			print(json.dumps(['done', 0, cache_update, timings]), flush=True)
			return
	# The build may truncate the old output in place. Keep verified bytes
	# only for this request, with one shared limit across all Cargo outputs.
	previous = {}
	if compress and local_outputs:
		if profile:
			start = perf_counter()
		remaining = PATCH_BUDGET
		for name, local in local_outputs.items():
			if not 128 <= local[0] <= remaining:
				continue
			try:
				path = destination(name)
				info = stamp(path)
				if not info or info[1] != local[0]:
					continue
				fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
				with os.fdopen(fd, 'rb') as f:
					data = verified_basis(f, local)
			except OSError:
				continue
			if data is not None:
				previous[name] = data
				remaining -= len(data)
		if profile:
			timings['snapshot'] = perf_counter() - start
	print('READY', flush=True)
	command_input = subprocess.DEVNULL if inline else None
	if persistent and not inline:
		# Spool redirected input so a command cannot consume the next request.
		command_input = stack.enter_context(tempfile.TemporaryFile())
		while True:
			n, = SIZE.unpack(read_exact(source, SIZE.size))
			if not n:
				break
			if not 0 < n <= BLOCK:
				sys.exit('distx: invalid input block')
			command_input.write(read_exact(source, n))
		command_input.seek(0)

	# Commands returning artifacts use length-prefixed stdout and file records.
	def relay(data, kind='stdout'):
		print(json.dumps([kind, len(data)]), flush=True)
		sys.stdout.buffer.write(data)
		sys.stdout.buffer.flush()

	def cargo_line(line, artifacts):
		try:
			record = json.loads(line)
		except ValueError:
			relay(line)
			return
		if record.get('reason') != 'compiler-artifact' or not record.get('executable'):
			return
		if not set(record['target']['kind']).intersection(('bin', 'example')):
			return
		name = os.path.relpath(record['executable'], root)
		if name.startswith('target/'):
			artifacts.add(name)
		else:
			relay(b'distx: skipping binary outside target/. Use --output for a custom path.\n', 'stderr')

	result = None
	def build():
		nonlocal result
		artifacts = {output} if output else set()
		if cargo:
			command.insert(2, '--message-format=json-render-diagnostics')
		if profile:
			start = perf_counter()
		with subprocess.Popen(command, cwd=root, stdin=command_input, stdout=subprocess.PIPE,
				stderr=subprocess.PIPE) as child, selectors.DefaultSelector() as streams:
			streams.register(child.stdout, selectors.EVENT_READ, 'stdout')
			streams.register(child.stderr, selectors.EVENT_READ, 'stderr')
			partial = b''
			while streams.get_map():
				for key, _ in streams.select():
					data = key.fileobj.read1(65536)
					if not data:
						streams.unregister(key.fileobj)
					elif cargo and key.data == 'stdout':
						lines = (partial + data).split(b'\n')
						partial = lines.pop()
						for row in lines:
							cargo_line(row + b'\n', artifacts)
					else:
						relay(data, key.data)
			if partial:
				cargo_line(partial, artifacts)
			status = child.wait()
			if profile:
				print(json.dumps(['command', perf_counter() - start]), flush=True)
			if status:
				return status if status > 0 else 128 - status

		if cargo and sorted(artifacts) != candidates:
			with tempfile.NamedTemporaryFile(dir=project, mode='w', delete=False) as tmp:
				json.dump(sorted(artifacts), tmp)
			os.replace(tmp.name, cargo_paths)

		for name in sorted(artifacts):
			path = destination(name)
			info = stamp(path)
			if not info:
				sys.exit('distx: missing or unsafe output: ' + name)
			if result_key is not None:
				result = (result_key, info)
			with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as f:
				size = info[1]
				executable = bool(info[4] & 0o111)
				local = local_outputs.get(name)
				if local and local[:2] == [size, executable]:
					if profile:
						start = perf_counter()
					same = fingerprint(f) == local[2] and stamp(path) == info
					if profile:
						timings['check'] += perf_counter() - start
					if same:
						print(json.dumps(['unchanged', name]), flush=True)
						continue
					f.seek(0)
				print(json.dumps(['file', name, size, executable]), flush=True)
				send_blocks(f, sys.stdout.buffer, size, compress, local, verify=True, timings=timings,
					previous=previous.get(name), flush_interval=8192)
			if stamp(path) != info:
				sys.exit('distx: output changed during transfer: ' + name)
		return 0

	try:
		status = build()
	except OSError as e:
		relay((f'distx: {e}\n').encode(), 'stderr')
		status = 127 if isinstance(e, FileNotFoundError) else 126
	last_result = result if status == 0 else None
	print(json.dumps(['done', status, cache_update, timings]), flush=True)

manifest_cache = None
last_result = None
signature_cache = {}
source = sys.stdin.buffer
persistent = len(sys.argv) > 1
while True:
	line = source.readline()
	if not line:
		break
	try:
		with ExitStack() as stack:
			request(line, stack)
	except (SystemExit, OSError, ValueError, zlib.error) as error:
		print(json.dumps(['error', str(error)]), flush=True)
		sys.exit(1)
	if not persistent:
		break
'''

def read_manifest(fd):
	with os.fdopen(fd, 'rb') as stream:
		records = stream.read().split(b'\0')
	files, times = {}, {}
	for record in records[:-1]:
		digest, mode, size, seconds, nanos, path = record.split(b' ', 5)
		name = os.fsdecode(path)
		files[name] = [digest.decode(), int(mode), int(size)]
		times[name] = int(seconds) * 10**9 + int(nanos)
	# Avoid uploading ignored files such as local credentials in a Git project.
	cwd = Path.cwd()
	if any((p / '.git').is_file() or (p / '.git/HEAD').is_file() for p in (cwd, *cwd.parents)):
		paths = b''.join(os.fsencode(name) + b'\0' for name in files)
		result = subprocess.run(['git', 'check-ignore', '-z', '--stdin'], input=paths,
			stdout=subprocess.PIPE)
		if result.returncode not in (0, 1):
			sys.exit('distx: cannot check ignored files')
		for path in result.stdout.split(b'\0')[:-1]:
			files.pop(os.fsdecode(path), None)
	return files, times

def send_file(stream, name, size, mtime, compress):
	with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as f:
		before = os.fstat(f.fileno())
		if before.st_size != size or before.st_mtime_ns != mtime:
			sys.exit('distx: changed during scan: ' + name)
		sent = send_blocks(f, stream, size, compress)
		if os.fstat(f.fileno()).st_ctime_ns != before.st_ctime_ns:
			sys.exit('distx: changed during transfer: ' + name)
	return sent

def forward_input(fd):
	try:
		while True:
			data = os.read(0, 65536)
			if not data:
				break
			while data:
				data = data[os.write(fd, data):]
	except OSError:
		pass
	finally:
		os.close(fd)

def output_path(name):
	path = Path(name)
	if (not name or path.is_absolute() or not path.name or '..' in path.parts or
		'.git' in path.parts or '.distx' in path.parts):
		sys.exit('distx: expected a workspace-relative output file: ' + name)
	if any(p.is_symlink() for p in (path, *path.parents)) or (path.exists() and not path.is_file()):
		sys.exit('distx: unsafe output path: ' + name)
	return path

def copy_record(stream, dest, size):
	if not isinstance(size, int) or size < 0:
		sys.exit('distx: invalid output size')
	while size:
		data = stream.read(min(size, 65536))
		if not data:
			sys.exit('distx: truncated build output')
		dest.write(data)
		size -= len(data)
	dest.flush()

class ArtifactCache:
	# Requests run in separate children, serialized by the session broker.
	# These anonymous mappings live only as long as the SSH worker.
	def __init__(self):
		import mmap
		# Keep the workspace key and digest even if the file list exceeds the cap.
		self.manifest = mmap.mmap(-1, 64 + SIZE.size + 8 * 1024 * 1024)
		self.slots = [mmap.mmap(-1, 1024 * 1024) for _ in range(CACHE_SLOTS)]
		self.remote = mmap.mmap(-1, 65 * CACHE_SLOTS)
		self.remote[:] = b" " * len(self.remote)

	def manifest_update(self, snapshot, files, payload):
		if self.manifest[:64] == snapshot:
			return None
		if self.manifest[:32] != snapshot[:32]:
			return files
		size, = SIZE.unpack_from(self.manifest, 64)
		if not size:
			return files
		start = 64 + SIZE.size
		previous = json.loads(self.manifest[start:start + size])
		changed = {name: info for name, info in files.items() if previous.get(name) != info}
		deleted = list(previous.keys() - files.keys())
		delta = [self.manifest[32:64].hex(), changed, deleted]
		return delta if len(json.dumps(delta)) < len(payload) else files

	def remember_manifest(self, snapshot, payload):
		start = 64 + SIZE.size
		if len(payload) > len(self.manifest) - start:
			payload = b''
		self.manifest[:64] = snapshot
		SIZE.pack_into(self.manifest, 64, len(payload))
		self.manifest[start:start + len(payload)] = payload

	def update_remote(self, digests):
		if len(digests) > CACHE_SLOTS or any(len(d) != 64 for d in digests):
			sys.exit('distx: invalid worker signature cache')
		self.remote[:] = ' '.join(digests).encode('ascii').ljust(len(self.remote))

	def has_signatures(self, digest):
		return digest.encode('ascii') in self.remote[:].split()

def artifact_stamp(st):
	return (st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns)

def check_destination(name, expected):
	path = output_path(name)
	try:
		current = artifact_stamp(path.lstat())
	except FileNotFoundError:
		current = None
	if current is not None and expected is None:
		sys.exit('distx: refusing to overwrite unverified local output: ' + name)
	if current != expected:
		sys.exit('distx: local output changed during build: ' + name)

def local_fingerprint(f, name, st, cache, verbose):
	stamp = artifact_stamp(st)
	if cache:
		path = os.path.abspath(name)
		slot = cache.slots[hash(path) % CACHE_SLOTS]
		# The hash selects a slot only. Compare the full key before reuse.
		key = json.dumps([path, stamp]).encode() + b'\n'
		if slot[:len(key)] == key:
			if verbose:
				print(f'[distx] Reused fingerprint for {name}', file=sys.stderr)
			slot.seek(len(key))
			return json.loads(slot.readline())

	signatures = []
	digest = fingerprint(f, signatures, st.st_size)
	if artifact_stamp(os.fstat(f.fileno())) != stamp:
		sys.exit('distx: local output changed during fingerprinting: ' + name)
	if cache:
		record = key + json.dumps([digest, signatures]).encode() + b'\n'
		if len(record) <= len(slot):
			slot[:len(record)] = record
	return digest, signatures

def local_artifacts(candidates, output, cargo, cache, verbose):
	known, stamps = {}, {}
	for name in candidates:
		if name != output and not (cargo and name.startswith('target/')):
			sys.exit('distx: unexpected output candidate')
		path = output_path(name)
		if not path.is_file():
			continue
		with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as f:
			st = os.fstat(f.fileno())
			stamps[name] = artifact_stamp(st)
			digest, signatures = local_fingerprint(f, name, st, cache, verbose)
			if cache and cache.has_signatures(digest):
				if verbose:
					print(f'[distx] Reused worker chunk signatures for {name}', file=sys.stderr)
				signatures = None
			known[name] = [st.st_size, bool(st.st_mode & 0o111), digest, signatures]
	return known, stamps

def report_time(label, seconds):
	print(f'[distx] {label}: {seconds * 1000:.2f} ms', file=sys.stderr)

def receive_outputs(proc, output, verbose, stamps, client, cache, profile):
	# Stage beside the destination. A failed command or SSH connection must
	# leave the last successful build untouched.
	pending = {}
	unchanged = set()
	stats = {}
	output_start = None
	reconstruction = 0
	source = TimedStream(proc.stdout) if profile else proc.stdout
	try:
		while True:
			line = proc.stdout.readline()
			if not line:
				sys.exit('distx: incomplete build response')
			kind, *args = json.loads(line)
			if kind == 'error':
				sys.exit(args[0])
			elif kind == 'command' and profile:
				output_start = perf_counter()
				report_time('Remote command', args[0])
			elif kind in ('stdout', 'stderr'):
				stream = sys.stdout if kind == 'stdout' else sys.stderr
				copy_record(proc.stdout, stream.buffer, *args)
			elif kind in ('unchanged', 'reused'):
				name, = args
				if name not in stamps or name in unchanged or name in pending:
					sys.exit('distx: unexpected unchanged output')
				if kind == 'reused' and (verbose or profile):
					print(f'[distx] Reused {name} (command skipped)', file=sys.stderr)
				unchanged.add(name)
			elif kind == 'file':
				if profile:
					start = perf_counter()
				name, size, executable = args
				path = output_path(name)
				expected = name == output if output else path.parts[0] == 'target'
				if name in pending or name in unchanged or name != str(path) or not expected:
					sys.exit('distx: unexpected output: ' + name)
				path.parent.mkdir(parents=True, exist_ok=True)
				with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
					pending[name] = tmp.name
					basis = nullcontext()
					if name in stamps:
						try:
							basis = os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), 'rb')
						except FileNotFoundError:
							sys.exit('distx: local output changed during build: ' + name)
					with basis as old:
						received, reused, patched = receive_blocks(source, tmp, size, old, verify=True)
					stats[name] = (received, size, reused, patched)
					os.fchmod(tmp.fileno(), 0o700 if executable else 0o600)
				if profile:
					reconstruction += perf_counter() - start
			elif kind == 'done':
				status, digests, timings = args
				if profile:
					report_time('Worker input validation (included in sync)', timings['validation'])
				if output_start is not None and (pending or unchanged):
					if timings['snapshot']:
						report_time('Worker snapshot (included in sync)', timings['snapshot'])
					# Worker and client timings overlap during a streamed download.
					report_time('Output retrieval (wall)', perf_counter() - output_start)
					report_time('  Worker output check', timings['check'])
					if pending:
						report_time('  Worker chunking and matching', timings['chunks'])
						report_time('  Worker compression', timings['compression'])
						report_time('  Client output read (includes worker wait)', source.elapsed)
						report_time('  Local reconstruction and verification', reconstruction - source.elapsed)
				if cache and digests is not None:
					cache.update_remote(digests)
				break
			else:
				sys.exit('distx: invalid build response')
		if client is None:
			if proc.stdout.read(1):
				sys.exit('distx: invalid build output')
			status = proc.wait() or status
		if status:
			return status
		# The forked helper may outlive a cancelled CLI. Discard its staged files.
		if client is not None and select([client], [], [], 0)[0]:
			sys.exit('distx: workspace client disconnected')
		if output and not pending and output not in unchanged:
			sys.exit('distx: missing build output')
		# Validate the whole batch before publishing any Cargo binary. A path
		# we never fingerprinted can only be created, never overwritten.
		for name in unchanged:
			check_destination(name, stamps[name])
			if verbose:
				print(f'[distx] Unchanged {name} (download skipped)', file=sys.stderr)
		for name in pending:
			check_destination(name, stamps.get(name))
		for name, tmp in pending.items():
			if name in stamps:
				if len(pending) > 1:
					check_destination(name, stamps[name])
				os.replace(tmp, name)
			else:
				# An exclusive link also protects a file created after the check.
				try:
					os.link(tmp, name)
				except FileExistsError:
					sys.exit('distx: local output changed during build: ' + name)
			if verbose:
				received, size, reused, patched = stats[name]
				if patched:
					print(f'[distx] Patched {patched} bytes of {name}', file=sys.stderr)
				print(f'[distx] Retrieved {name} ({received} bytes transferred for {size} bytes, '
					f'{reused} reused locally)', file=sys.stderr)
		return 0
	finally:
		for tmp in pending.values():
			try:
				os.unlink(tmp)
			except FileNotFoundError:
				pass

def ssh_command(host):
	return ['ssh', '-T', '--', host, 'python3 -I -c ' + shlex.quote(RECEIVER)]

def workspace(manifest, host, flags, output, command, worker=None, client=None, cache=None):
	verbose = bool(flags & 1)
	profile = bool(flags & 2)
	if profile:
		start = perf_counter()
	files, times = read_manifest(manifest)
	if not host:
		for name, info in files.items():
			print(info[0], name, sep='  ')
		return 0

	if output:
		output = str(output_path(output))
		files.pop(output, None)
		known, stamps = local_artifacts([output], output, False, cache, verbose)
	cargo = (not output and Path(command[0]).name == 'cargo' and command[1:2] == ['build']
		and not any(arg.startswith('--message-format') for arg in command))
	key = hashlib.sha256(os.fsencode(socket.gethostname() + '\0' + os.getcwd())).hexdigest()
	compress = os.environ.get('DISTX_COMPRESS') != '0'
	connection = nullcontext(worker) if worker else subprocess.Popen(
		ssh_command(host), stdin=subprocess.PIPE, stdout=subprocess.PIPE)
	with connection as proc:
		if verbose and worker is not None:
			print('[distx] Transport: persistent workspace worker', file=sys.stderr)
		version = hashlib.sha256(RECEIVER.encode()).hexdigest() if worker is not None else ''
		# Only skip the follow-up when we already know the output path and
		# the command has no input. Redirected files keep their normal framing.
		inline = None
		if worker is not None and output and (os.isatty(0) or os.path.samestat(
				os.fstat(0), os.stat(os.devnull))):
			inline = known
		update = files
		if worker is not None:
			# Exclude mtimes and sort paths so only build inputs affect the digest.
			payload = json.dumps(files, sort_keys=True, separators=(',', ':')).encode()
			client.sendall(struct.pack('!I', len(payload)) + payload)
			digest = client.recv(32, socket.MSG_WAITALL)
			if len(digest) != 32:
				sys.exit('distx: missing manifest digest')
			snapshot = bytes.fromhex(key) + digest
			update = cache.manifest_update(snapshot, files, payload)
		reuse = bool(flags & 4) and inline is not None
		if reuse and Path(command[0]).name in ('make', 'gmake'):
			# Explicit rebuilds always run, including combined short options.
			if any(arg == '--always-make' or re.match(r'^-[^-]*B', arg) for arg in command[1:]):
				reuse = False
		header = [key, update, command, output, cargo, compress, version, inline, profile, reuse]
		proc.stdin.write(json.dumps(header).encode() + b'\n')
		if worker is not None:
			proc.stdin.write(digest)
		proc.stdin.flush()
		reply = proc.stdout.readline()
		if not reply:
			sys.exit('distx: no workspace response. Check SSH and Python 3 on the host.')
		response = json.loads(reply)
		manifest_retry = worker is not None and response == ['manifest']
		if manifest_retry:
			update = files
			proc.stdin.write(payload + b'\n')
			proc.stdin.flush()
			response = json.loads(proc.stdout.readline())
		if response[0] == 'error':
			sys.exit(response[1])
		needed, removed, candidates = response
		if inline is None:
			if not output:
				known, stamps = local_artifacts(candidates, output, cargo, cache, verbose)
			proc.stdin.write(json.dumps(known).encode() + b'\n')
		sent = 0
		for name in needed:
			sent += send_file(proc.stdin, name, files[name][2], times[name], compress)
		if needed or inline is None:
			proc.stdin.write(b'!')
		if worker is not None and inline is None:
			if not os.isatty(0):
				while True:
					data = os.read(0, BLOCK)
					if not data:
						break
					proc.stdin.write(SIZE.pack(len(data)))
					proc.stdin.write(data)
			proc.stdin.write(SIZE.pack(0))
		proc.stdin.flush()
		reply = proc.stdout.readline()
		if reply != b'READY\n':
			if reply.startswith(b'["error",'):
				sys.exit(json.loads(reply)[1])
			sys.exit('distx: workspace synchronization failed')
		if worker is not None and update is not None:
			cache.remember_manifest(snapshot, payload)
		if profile:
			report_time('Workspace sync', perf_counter() - start)
		if verbose:
			if update is None:
				print('[distx] Reused workspace manifest (32-byte digest)', file=sys.stderr)
			elif isinstance(update, list):
				print(f'[distx] Manifest delta: {len(update[1])} updated, {len(update[2])} removed',
					file=sys.stderr)
			print(f'[distx] Sync: {len(needed)} sent, {len(files)-len(needed)} unchanged, '
				f'{removed} removed', file=sys.stderr)
			if inline is not None and not needed and not manifest_retry:
				print('[distx] Sync and build sent in one request', file=sys.stderr)
			if needed:
				total = sum(files[name][2] for name in needed)
				print(f'[distx] Uploaded {sent} bytes for {total} bytes', file=sys.stderr)
		if worker is None:
			# Forward stdin only after the receiver has consumed the workspace.
			writer = os.dup(proc.stdin.fileno())
			proc.stdin.close()
			threading.Thread(target=forward_input, args=(writer,), daemon=True).start()
		return receive_outputs(proc, output, verbose, stamps, client, cache, profile)

def receive_fd(sock, allow_eof=False):
	tag, fds, _, _ = socket.recv_fds(sock, 1, 1)
	if allow_eof and not tag:
		return None
	if tag != b'W' or len(fds) != 1:
		raise ValueError('missing workspace descriptor')
	return fds[0]

def local_request(client, host, worker, cache):
	client.sendall(b'W')
	for target in range(3):
		fd = receive_fd(client)
		os.dup2(fd, target)
		os.close(fd)
	manifest = receive_fd(client)
	with client.makefile('rb') as stream:
		mask, flags, size = stream.readline().split()
		fields = read_exact(stream, int(size)).split(b'\0')
	cwd, output, *fields = fields
	end = fields.index(b'')
	if len(fields) < end + 3 or fields[-1]:
		raise ValueError('truncated workspace request')
	os.chdir(cwd)
	os.umask(int(mask))
	os.environb.clear()
	os.environb.update(entry.split(b'=', 1) for entry in fields[:end])
	command = [os.fsdecode(arg) for arg in fields[end+1:-1]]
	return workspace(manifest, host, int(flags), os.fsdecode(output), command, worker, client, cache)

def serve(host):
	cache = ArtifactCache()
	ssh = ssh_command(host)
	ssh[-1] += ' ' + hashlib.sha256(RECEIVER.encode()).hexdigest()
	# Only the child touches the SSH streams. Fork after imports so requests
	# share startup costs while cwd, stdio and environment stay private.
	with socket.socket(fileno=0) as broker, subprocess.Popen(
			ssh, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as worker:
		while True:
			# EOF or unsolicited output means the remote stream is no longer usable.
			readable, _, _ = select([broker, worker.stdout], [], [])
			if worker.stdout in readable:
				break
			fd = receive_fd(broker, allow_eof=True)
			if fd is None:
				break
			with socket.socket(fileno=fd) as client:
				pid = os.fork()
				if pid == 0:
					try:
						status = local_request(client, host, worker, cache)
						client.sendall(bytes([status]))
						os._exit(0)
					except BaseException as error:
						# Never unwind the parent's Popen context in the child.
						try:
							print(f'distx: workspace helper: {error}', file=sys.stderr, flush=True)
						finally:
							os._exit(1)
			if os.waitpid(pid, 0)[1]:
				# A partial response cannot be used for another build.
				return 1
			broker.sendall(b'K')
	return 0

def run():
	if sys.argv[1] == '--serve':
		return serve(sys.argv[2])
	os.chdir(sys.argv[2])
	host, flags, output, *command = sys.argv[3:]
	return workspace(int(sys.argv[1]), host, int(flags), output, command)

if __name__ == '__main__':
	try:
		sys.exit(run())
	except (OSError, ValueError, KeyError, zlib.error) as error:
		sys.exit(f'distx: workspace sync failed: {error}')
