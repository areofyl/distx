"""Read-only FUSE backend for the demand experiment. One serving thread."""
import ctypes as c
import errno
import mmap
import os
import shlex
import stat
import subprocess
import sys
from pathlib import Path

String, Pointer, Number = c.c_char_p, c.c_void_p, c.c_int64
Output = c.POINTER(Number)
Lookup = c.CFUNCTYPE(c.c_int, String, Output, Output)
List = c.CFUNCTYPE(c.c_int, String, Pointer, Number)
Read = c.CFUNCTYPE(c.c_int, String, Pointer, c.c_size_t, Number)
Visit = c.CFUNCTYPE(c.c_int, String, Number)

def library(directory):
	target = Path(directory).resolve() / 'source.so'
	package = 'fuse' if sys.platform.startswith('openbsd') else 'fuse3'
	flags = subprocess.check_output(['pkg-config', '--cflags', '--libs', package], text=True)
	subprocess.run(['cc', '-O2', '-Wall', '-Wextra', '-Werror', '-shared', '-fPIC',
		'sourcefs.c', '-o', target, *shlex.split(flags)], check=True, stdout=sys.stderr)
	lib = c.CDLL(str(target))
	lib.source_init.argtypes = [Lookup, List, Read]
	lib.source_init.restype = None
	lib.source_emit.argtypes = [Pointer, String, Number]
	lib.source_mount.argtypes = [String]
	lib.probe_stat.argtypes = [String, Output, Output]
	lib.probe_open.argtypes = [String, c.c_int]
	lib.probe_list.argtypes = [String, Visit, Number]
	lib.probe_read.argtypes = [String, Pointer, c.c_size_t, Number]
	return lib

class Source:
	def __init__(self, lib, entries, fetch, cache):
		self.lib = lib
		self.fetch = fetch
		self.cache = cache
		self.offsets = {}
		self.hits = None
		self.files = {}
		self.dirs = {b'/': set()}
		self.error = None
		for name, (size, executable, ns) in entries.items():
			path = b'/' + os.fsencode(name)
			if any(part in (b'', b'.', b'..') for part in path[1:].split(b'/')):
				raise ValueError('invalid source path')
			mode = stat.S_IFREG | (0o555 if executable else 0o444)
			self.files[path] = (mode, size, ns)
			while path != b'/':
				parent, _, leaf = path.rpartition(b'/')
				parent = parent or b'/'
				children = self.dirs.setdefault(parent, set())
				if leaf in children:
					break
				children.add(leaf)
				path = parent
		if self.files.keys() & self.dirs.keys():
			raise ValueError('input is both file and directory')
		for path, names in self.dirs.items():
			self.dirs[path] = [b'.', b'..', *sorted(names)]
		# Keep the C callback objects alive until fuse_main returns.
		self.callbacks = (Lookup(self.guard(self.lookup)), List(self.guard(self.listing)),
			Read(self.guard(self.read)))
		lib.source_init(*self.callbacks)

	def guard(self, call):
		# ctypes cannot propagate Python exceptions into the FUSE loop.
		def invoke(*args):
			if self.error:
				return -errno.EIO
			try:
				return call(*args)
			except BaseException as error:
				self.error = error
				return -errno.EIO
		return invoke

	def lookup(self, path, size, mtime):
		if path in self.dirs:
			return stat.S_IFDIR | 0o555
		if path not in self.files:
			return -errno.ENOENT
		mode, size[0], mtime[0] = self.files[path]
		return mode

	def listing(self, path, handle, offset):
		if path not in self.dirs:
			return -errno.ENOTDIR if path in self.files else -errno.ENOENT
		names = self.dirs[path]
		for i in range(offset, len(names)):
			if self.lib.source_emit(handle, names[i], i + 1):
				break
		return 0

	def store(self, path, payload, prediction=None):
		mode, size, _ = self.files[path]
		if len(payload) != size + 1 or payload[0] != bool(mode & 0o111):
			raise ValueError('file no longer matches source metadata')
		start = self.cache.seek(0, os.SEEK_END)
		self.cache.write(memoryview(payload)[1:])
		self.offsets[path] = (start, prediction)

	def preload(self, names, receive):
		if not names:
			return
		# The mount serves reads in a child process. Share one hit byte per
		# prediction so the parent can discard unused hints after unmounting.
		self.hits = mmap.mmap(-1, len(names))
		for index, name in enumerate(names):
			self.store(b'/' + os.fsencode(name), receive(), index)
		self.cache.flush()

	def unused(self):
		if self.hits is None:
			return []
		return [i for i in range(len(self.hits)) if not self.hits[i]]

	def read(self, path, dest, count, offset):
		if path not in self.files:
			return -errno.EISDIR if path in self.dirs else -errno.ENOENT
		mode, size, _ = self.files[path]
		if not count or offset >= size:
			return 0
		if path not in self.offsets:
			self.store(path, self.fetch(os.fsdecode(path[1:])))
		start, prediction = self.offsets[path]
		if prediction is not None:
			self.hits[prediction] = 1
		self.cache.seek(start + offset)
		data = self.cache.read(min(count, size - offset))
		c.memmove(dest, data, len(data))
		return len(data)
