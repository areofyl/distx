"""Cache local signatures and stage verified outputs on the client."""
from contextlib import contextmanager, nullcontext
import fcntl
import hashlib
import json
import os
from pathlib import Path
from select import select
import stat
import sys
import tempfile
from time import perf_counter
import zlib

from .products import eligible, load_outputs, save_outputs
from .transfer import CACHE_SLOTS, SIZE, TimedStream, fingerprint, receive_blocks

def output_path(name):
	path = Path(name)
	if (not name or path.is_absolute() or not path.name or '..' in path.parts or
		'.git' in path.parts or '.distx' in path.parts):
		sys.exit('distx: expected a workspace-relative output file: ' + name)
	if any(p.is_symlink() for p in (path, *path.parents)) or (path.exists() and not path.is_file()):
		sys.exit('distx: unsafe output path: ' + name)
	return path

def copy_record(stream, dest, size, digest=None):
	if not isinstance(size, int) or size < 0:
		sys.exit('distx: invalid output size')
	while size:
		data = stream.read(min(size, 65536))
		if not data:
			sys.exit('distx: truncated build output')
		if digest is not None:
			digest.update(data)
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
		encoded = self.manifest[start:start + abs(size)]
		previous = json.loads(zlib.decompress(encoded) if size < 0 else encoded)
		changed = {name: info for name, info in files.items() if previous.get(name) != info}
		deleted = list(previous.keys() - files.keys())
		delta = [self.manifest[32:64].hex(), changed, deleted]
		return delta if len(json.dumps(delta)) < len(payload) else files

	def remember_manifest(self, snapshot, payload):
		start = 64 + SIZE.size
		# A negative length marks compressed JSON in the local session only.
		# Large source trees can still send deltas without growing the mapping.
		capacity = len(self.manifest) - start
		size = len(payload)
		if capacity < size <= 8 * capacity:
			payload = zlib.compress(payload, 1)
			size = -len(payload)
		if len(payload) > capacity:
			payload = b''
			size = 0
		self.manifest[:64] = snapshot
		SIZE.pack_into(self.manifest, 64, size)
		self.manifest[start:start + len(payload)] = payload

	def update_remote(self, digests):
		if len(digests) > CACHE_SLOTS or any(len(d) != 64 for d in digests):
			sys.exit('distx: invalid worker signature cache')
		self.remote[:] = ' '.join(digests).encode('ascii').ljust(len(self.remote))

	def has_signatures(self, digest):
		return digest.encode('ascii') in self.remote[:].split()

def artifact_stamp(st):
	return (st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns)

class InstalledOutputs:
	"""Only replace files the client installed and the user left untouched."""
	def __init__(self, key, inputs, selected):
		self.path = Path.home() / '.distx' / 'outputs' / key
		self.stamps = {}
		for name, expected in load_outputs(self.path).items():
			if name in selected:
				continue
			# Even explicitly requested hidden paths stay out of implicit uploads.
			# Only eligible paths can be replaced by automatic discovery.
			inputs.pop(name, None)
			if not eligible(name):
				continue
			try:
				current = artifact_stamp(os.lstat(name))
			except (FileNotFoundError, NotADirectoryError):
				continue
			if list(current) == expected:
				self.stamps[name] = current
		self.inputs = inputs

	@contextmanager
	def lock(self):
		self.path.parent.parent.mkdir(mode=0o700, exist_ok=True)
		self.path.parent.mkdir(mode=0o700, exist_ok=True)
		with self.path.with_suffix('.lock').open('a') as lock:
			fcntl.flock(lock, fcntl.LOCK_EX)
			yield

	def remember(self, versions):
		# Another build may have published disjoint outputs while we waited.
		records = load_outputs(self.path)
		records.update(versions)
		save_outputs(self.path, records)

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

def copy_output(tmp, size, origin, digest, pending, unchanged, stamps):
	# Only an earlier verified output in this response can supply the bytes.
	if origin in unchanged:
		check_destination(origin, stamps[origin])
		path = origin
	elif origin in pending and pending[origin] != tmp.name:
		path = pending[origin]
	else:
		sys.exit('distx: unknown duplicate output source')
	with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as f:
		info = os.fstat(f.fileno())
		if not stat.S_ISREG(info.st_mode) or info.st_size != size:
			sys.exit('distx: invalid duplicate output source')
		checksum = hashlib.sha256()
		copy_record(f, tmp, size, checksum)
	if checksum.hexdigest() != digest:
		sys.exit('distx: duplicate output checksum mismatch')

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

def local_artifacts(candidates, requested, cache, verbose, installed=None):
	known, stamps = {}, {}
	for name in candidates:
		if installed is not None:
			if name not in installed.stamps:
				continue
			check_destination(name, installed.stamps[name])
		elif name not in requested:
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

def check_client(client):
	if client is not None and select([client], [], [], 0)[0]:
		sys.exit('distx: workspace client disconnected')

def publish(pending, stamps, installed, client):
	"""Roll back completed installs if a later file or ownership update fails."""
	backups = {}
	written = {}
	try:
		for name, tmp in pending.items():
			check_client(client)
			check_destination(name, stamps.get(name))
			if name in stamps:
				# An ownership update can fail even after a single rename.
				if installed is not None or len(pending) > 1:
					backup = tmp + '.old'
					os.link(name, backup, follow_symlinks=False)
					backups[name] = backup
				os.replace(tmp, name)
			else:
				try:
					os.link(tmp, name)
				except FileExistsError:
					sys.exit('distx: local output changed during build: ' + name)
				written[name] = artifact_stamp(os.lstat(name))
				os.unlink(tmp)
			written[name] = artifact_stamp(os.lstat(name))
		if installed is not None and pending:
			check_client(client)
			installed.remember(written)
	except BaseException:
		restored = []
		for name in reversed(list(written)):
			# Never undo an unrelated local edit made during publication.
			if not Path(name).exists() or artifact_stamp(os.lstat(name)) != written[name]:
				if name in backups:
					print('distx: previous output retained at ' + backups.pop(name), file=sys.stderr)
				continue
			if name in backups:
				os.replace(backups.pop(name), name)
				restored.append(name)
			else:
				os.unlink(name)
		# Linking and unlinking a backup changes ctime even if rename failed.
		for name, backup in backups.items():
			if os.path.samestat(os.lstat(backup), os.lstat(name)):
				restored.append(name)
			os.unlink(backup)
		if restored and installed is not None:
			# A failed explicit build must not claim a user's preexisting file.
			owned = {name: artifact_stamp(os.lstat(name)) for name in restored
				if name in installed.stamps}
			if owned:
				installed.remember(owned)
		raise
	for backup in backups.values():
		os.unlink(backup)

def receive_outputs(proc, requested, verbose, stamps, client, cache, profile, codec, installed=None, persistent=False):
	# Stage beside the destination. A failed command or SSH connection must
	# leave the last successful build untouched.
	automatic = installed is not None and not requested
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
			elif kind in ('file', 'copy'):
				if profile:
					start = perf_counter()
				if kind == 'copy':
					name, size, executable, origin, digest = args
				else:
					name, size, executable = args
				path = output_path(name)
				if automatic:
					expected = eligible(name) and name not in installed.inputs
				else:
					expected = name in requested
				if name in pending or name in unchanged or name != str(path) or not expected:
					sys.exit('distx: unexpected output: ' + name)
				path.parent.mkdir(parents=True, exist_ok=True)
				with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
					pending[name] = tmp.name
					if kind == 'copy':
						copy_output(tmp, size, origin, digest, pending, unchanged, stamps)
						stats[name] = (0, size, size, 0)
						if verbose:
							print(f'[distx] Deduplicated {name} from {origin}', file=sys.stderr)
					else:
						basis = nullcontext()
						if name in stamps:
							try:
								basis = os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), 'rb')
							except FileNotFoundError:
								sys.exit('distx: local output changed during build: ' + name)
						with basis as old:
							received, reused, patched = receive_blocks(source, tmp, size, old, verify=True, codec=codec)
						stats[name] = (received, size, reused, patched)
					os.fchmod(tmp.fileno(), 0o700 if executable else 0o600)
				if profile:
					reconstruction += perf_counter() - start
			elif kind == 'done':
				status, digests, timings = args
				# Only an explicit successful exit status permits publication.
				if type(status) is not int or not 0 <= status <= 255:
					raise ValueError('invalid build exit status')
				if profile:
					report_time('Worker input validation (included in sync)', timings['validation'])
					for key, label in [('lookup', 'cache lookup'), ('receive', 'input receive'),
						('publish', 'cache publication'), ('install', 'tree installation')]:
						report_time('Worker ' + label + ' (included in sync)', timings[key])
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
		if not persistent:
			if proc.stdout.read(1):
				sys.exit('distx: invalid build output')
			status = proc.wait() or status
		if status:
			return status
		with installed.lock() if installed is not None and pending else nullcontext():
			# The forked helper may outlive a cancelled CLI. Discard its staged files.
			check_client(client)
			missing = requested.difference(pending, unchanged)
			if missing:
				sys.exit('distx: missing build output: ' + min(missing))
			# A different command may have produced the same output before. It
			# wasn't a delta basis, but still has a verified local identity.
			if automatic:
				for name in pending:
					if name in installed.stamps:
						stamps[name] = installed.stamps[name]
			# Validate the entire batch before publishing any file.
			for name in unchanged:
				check_destination(name, stamps[name])
				if verbose:
					print(f'[distx] Unchanged {name} (download skipped)', file=sys.stderr)
			for name in pending:
				check_destination(name, stamps.get(name))
			publish(pending, stamps, installed, client)
			for name in pending:
				if verbose:
					received, size, reused, patched = stats[name]
					if patched:
						print(f'[distx] Patched {patched} bytes of {name}', file=sys.stderr)
					print(f'[distx] Retrieved {name} ({received} bytes transferred for {size} bytes, '
						f'{reused} reused locally)', file=sys.stderr)
	finally:
		for tmp in pending.values():
			try:
				os.unlink(tmp)
			except FileNotFoundError:
				pass
	return 0
