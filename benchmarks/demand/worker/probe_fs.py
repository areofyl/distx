"""Drive the native FUSE operation table without mounting anything."""
import ctypes as c
import errno
import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
from time import monotonic

from files import receive
from source import Number, Source, Visit, library

def fetch(name):
	print(json.dumps(['fetch', name]), flush=True)
	return receive(sys.stdin.buffer)

def check(value):
	if value < 0:
		raise OSError(-value, os.strerror(-value))
	return value

def probe(source, name, metadata_only):
	lib = source.lib
	path = b'/' + os.fsencode(name)
	size, mtime = Number(), Number()
	mode = check(lib.probe_stat(path, c.byref(size), c.byref(mtime)))
	if not stat.S_ISREG(mode):
		raise ValueError('expected a regular file')
	parent, _, leaf = path.rpartition(b'/')
	seen = []
	@Visit
	def collect(entry, next_offset):
		# Model a full kernel buffer every 16 entries and resume via cookies.
		if len(seen) == limit:
			return 1
		seen.append((entry, next_offset))
		return 0
	while True:
		limit = len(seen) + 16
		check(lib.probe_list(parent or b'/', collect, seen[-1][1] if seen else 0))
		if len(seen) < limit:
			break
	names = [n for n, _ in seen]
	if leaf not in names or names != source.dirs[parent or b'/']:
		raise ValueError('directory listing was incomplete')
	check(lib.probe_open(path, os.O_RDONLY))
	if lib.probe_open(path, os.O_WRONLY) != -errno.EROFS:
		raise ValueError('writable input')
	if metadata_only and source.offsets:
		raise ValueError('metadata operation fetched content')
	result = dict(size=size.value, executable=bool(mode & 0o111), mtime_ns=mtime.value,
		siblings=len(names) - 2)
	if metadata_only:
		return result
	buf = c.create_string_buffer(65536)
	for turn in range(2):
		h = hashlib.sha256()
		offset = 0
		while True:
			n = check(lib.probe_read(path, buf, len(buf), offset))
			if not n:
				break
			h.update(buf[:n])
			offset += n
		if offset != size.value or (turn and h.hexdigest() != result['sha256']):
			raise ValueError('inconsistent reads')
		result['sha256'] = h.hexdigest()
	return result

def replay(source, names):
	# Repeat the input set without running a compiler or requiring a mount.
	# Digest each file independently to check the bytes in request order.
	lib = source.lib
	buf = c.create_string_buffer(65536)
	result = hashlib.sha256()
	for name in names:
		path = b'/' + os.fsencode(name)
		check(lib.probe_open(path, os.O_RDONLY))
		offset = 0
		digest = hashlib.sha256()
		while True:
			n = check(lib.probe_read(path, buf, len(buf), offset))
			if not n:
				break
			digest.update(buf[:n])
			offset += n
		result.update(digest.digest())
	return dict(replayed=len(names), sha256=result.hexdigest())

def main():
	entries, path, metadata_only, mount, command, predictions = json.loads(receive(sys.stdin.buffer))
	with tempfile.TemporaryDirectory(dir='.') as work, tempfile.TemporaryFile(dir=work) as cache:
		lib = library(work)
		start = monotonic()
		source = Source(lib, entries, fetch, cache)
		ready = monotonic()
		source.preload(predictions, lambda: receive(sys.stdin.buffer))
		loaded = monotonic()
		try:
			if isinstance(path, list):
				result = replay(source, path)
			elif mount:
				from mount_fs import mounted, check_file, build
				with mounted(source) as root:
					result = build(root, command, path) if command else check_file(root, path, metadata_only)
			else:
				result = probe(source, path, metadata_only)
		finally:
			if source.error:
				raise source.error
		result.update(index_s=round(ready-start, 4), preload_s=round(loaded-ready, 4),
			probe_s=round(monotonic()-loaded, 4), unused=source.unused())
		print(json.dumps(['done', result]), flush=True)

if __name__ == '__main__':
	try:
		main()
	except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError) as error:
		print(json.dumps(['error', str(error)]), flush=True)
		sys.exit(1)
