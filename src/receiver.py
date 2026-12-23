"""Synchronize the worker tree, run the command and return its artifacts."""
from collections import Counter
from contextlib import ExitStack
import hashlib
import re
import selectors
import subprocess
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
from time import perf_counter, sleep
import zlib

from . import storage
from .changes import report, snapshot
from .products import load_outputs, save_outputs, select_products
from .hooks import adapters
from .transfer import BLOCK, CACHE_SLOTS, PATCH_BUDGET, SIZE, fingerprint, read_exact
from .transfer import compression_mode, receive_blocks, send_blocks, verified_basis

class PacedWriter:
	"""Space artifact writes without banking unused bandwidth during a stall."""
	def __init__(self, stream, kib):
		self.stream = stream
		self.rate = kib * 1024
		# Aim for a write every 5 ms, keeping bursts between 1 and 64 KiB.
		self.step = min(BLOCK, max(1024, self.rate // 200))
		self.deadline = 0

	def write(self, data):
		data = memoryview(data)
		for start in range(0, len(data), self.step):
			chunk = data[start:start + self.step]
			now = perf_counter()
			if self.deadline > now:
				sleep(self.deadline - now)
			elif now - self.deadline > 0.030:
				# Tolerate coarse sleep timers, but discard credit after stalls.
				self.deadline = now
			self.stream.write(chunk)
			self.flush()
			self.deadline += len(chunk) / self.rate

	def flush(self):
		self.stream.flush()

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

def product_key(command, generic):
	# Parallelism changes should not strand products on no-op builds.
	# Only fold a leading numeric jobs option. Never rewrite the executed
	# command, arguments to a nested program, or the command-reuse key.
	args = command.copy()
	if len(args) > 1 and re.fullmatch(r'(-j|--jobs=)[1-9][0-9]*', args[1]):
		args[1] = None
	elif (len(args) > 2 and args[1] in ('-j', '--jobs') and
			re.fullmatch(r'[1-9][0-9]*', args[2])):
		args[1:3] = [None]
	identity = [None, args] if generic else args
	return hashlib.sha256(json.dumps(identity).encode()).hexdigest()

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

	(key, files, command, requested, parser, compress, version, local_outputs,
		profile, reuse, kib, discover, automatic, generic) = json.loads(line)
	tools = None if generic else adapters
	timings = dict(snapshot=0, check=0, chunks=0, compression=0) if profile else None
	if persistent and version != sys.argv[1]:
		sys.exit('distx: workspace worker changed. Disconnect and reconnect to update it.')
	storage.check_key(key)
	project = storage.private_dir(storage.workspaces() / key)
	stack.enter_context(storage.workspace_lock(project, create=True))
	root = storage.private_dir(project / 'tree')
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
	# Check all removals before changing the tree or acknowledging the manifest.
	for name in removed:
		try:
			mode = destination(name).lstat().st_mode
		except FileNotFoundError:
			continue
		if not stat.S_ISREG(mode):
			sys.exit('distx: input changed type on worker: ' + name)
	if profile:
		timings['validation'] = perf_counter() - start
	# Known output names let the client advertise delta bases up front.
	candidates = requested
	if parser and (not tools or parser not in tools.PARSERS):
		sys.exit('distx: unsupported output parser')
	parse = tools.PARSERS[parser] if parser else None
	if parse:
		hints = project / (parser + '-outputs.json')
		candidates = load_outputs(hints) or []
	if automatic or discover:
		# A cached adapter hint must not select products for a generic request.
		history = project / 'products' / product_key(command, generic)
		selected = load_outputs(history)
		if automatic:
			candidates = sorted(selected)
	# Agree on the full-file codec in the existing sync handshake.
	compress = compression_mode(compress)
	print(json.dumps([needed, len(removed), candidates, compress]), flush=True)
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
				receive_blocks(source, tmp, remaining, codec=compress)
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
	if reuse and persistent and inline and len(requested) == 1:
		output = requested[0]
		result_key = (manifest_cache[:3], command, output)
		local = local_outputs.get(output)
		if (not needed and not removed and local and last_result and last_result[0] == result_key
				and matches_result(output, last_result[1], local)):
			print('READY', flush=True)
			print(json.dumps(['reused', output]))
			print(json.dumps(['done', 0, cache_update, timings]), flush=True)
			return
	# The build may truncate the old output in place. Keep verified bytes
	# only for this request, with one shared limit across all outputs.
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

	result = None
	artifacts = set(requested)
	def build():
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
					elif parse and key.data == 'stdout':
						lines = (partial + data).split(b'\n')
						partial = lines.pop()
						for row in lines:
							parse(row + b'\n', root, artifacts, relay)
					else:
						relay(data, key.data)
			if partial:
				parse(partial, root, artifacts, relay)
			status = child.wait()
			if profile:
				print(json.dumps(['command', perf_counter() - start]), flush=True)
			if status:
				return status if status > 0 else 128 - status

		if parse and sorted(artifacts) != candidates:
			save_outputs(hints, sorted(artifacts))
		return 0

	def send_outputs():
		nonlocal result
		dest = PacedWriter(sys.stdout.buffer, kib) if kib else sys.stdout.buffer
		# Prefer local delta bases so a missing sibling can reuse an unchanged file.
		outputs = {}
		sizes = Counter()
		for name in sorted(artifacts, key=lambda n: (n not in local_outputs, n)):
			path = destination(name)
			info = stamp(path)
			if not info:
				sys.exit('distx: missing or unsafe output: ' + name)
			outputs[name] = (path, info)
			sizes[info[1]] += 1

		origins = {}
		links = {}
		for name, (path, info) in outputs.items():
			if result_key is not None:
				result = (result_key, info)
			with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as f:
				size = info[1]
				executable = bool(info[4] & 0o111)
				local = local_outputs.get(name)
				comparable = local and local[:2] == [size, executable]
				if comparable or sizes[size] > 1:
					if profile:
						start = perf_counter()
					identity = (os.fstat(f.fileno()).st_dev, *info)
					if identity not in links:
						links[identity] = fingerprint(f)
						f.seek(0)
					digest = links[identity]
					if stamp(path) != info:
						sys.exit('distx: output changed during transfer: ' + name)
					if profile:
						timings['check'] += perf_counter() - start
					origin = origins.setdefault((size, digest), name)
					if comparable and digest == local[2]:
						print(json.dumps(['unchanged', name]), flush=True)
						continue
					if origin != name:
						print(json.dumps(['copy', name, size, executable, origin, digest]), flush=True)
						continue
				print(json.dumps(['file', name, size, executable]), flush=True)
				send_blocks(f, dest, size, compress, local, verify=True, timings=timings,
					previous=previous.get(name), flush_interval=8192)
			if stamp(path) != info:
				sys.exit('distx: output changed during transfer: ' + name)

	# Snapshot after uploads and while holding the workspace lock. Keep the
	# report on the diagnostic stream, including partial outputs on failure.
	original = {name: stamp(destination(name)) for name in requested}
	if discover or automatic:
		before = snapshot(root)
	try:
		status = build()
	except OSError as e:
		relay((f'distx: {e}\n').encode(), 'stderr')
		status = 127 if isinstance(e, FileNotFoundError) else 126
	# A failed recipe can leave a newer target that a timestamp-based build
	# will accept on retry. Keep its last failed version outside the tree.
	if status:
		for name, prior in original.items():
			path = destination(name)
			current_output = stamp(path)
			if current_output and current_output != prior:
				failed = storage.private_dir(project / 'failed')
				os.replace(path, failed / hashlib.sha256(os.fsencode(name)).hexdigest())
	if discover or automatic:
		after = snapshot(root)
		if discover or status:
			relay(report(before, after), 'stderr')
		if not status:
			products = select_products(root, before, after, files, selected, tools)
			if products != selected:
				save_outputs(history, products)
			if automatic:
				artifacts.update(products)
				if not artifacts:
					relay(b'[distx] No build products detected. Use --output to select a file.\n', 'stderr')
	if not status:
		send_outputs()
	storage.enforce(project, relay)
	last_result = result if status == 0 else None
	print(json.dumps(['done', status, cache_update, timings]), flush=True)

def main():
	global manifest_cache, last_result, signature_cache, source, persistent
	manifest_cache = None
	last_result = None
	signature_cache = {}
	source = sys.stdin.buffer
	if sys.argv[1:] == ['--storage']:
		action, value, apply = json.loads(source.readline())
		print(json.dumps(storage.manage(action, value, apply)))
		return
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
