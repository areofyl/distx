"""Shared framing and directory traversal for the demand experiment."""
from contextlib import contextmanager
import os
import struct
import zlib

SIZE = struct.Struct('!Q')

def send(stream, data):
	payload = zlib.compress(data, 1)
	stream.write(SIZE.pack(len(payload)))
	stream.write(payload)
	return len(payload)

def receive(stream):
	size, = SIZE.unpack(stream.read(SIZE.size))
	data = stream.read(size)
	if len(data) != size:
		raise EOFError('truncated demand response')
	return zlib.decompress(data)

@contextmanager
def parent(root, name, create=False):
	parts = name.split('/')
	if any(part in ('', '.', '..') for part in parts):
		raise ValueError('invalid input path')
	flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
	fd = os.open(root, flags)
	try:
		for part in parts[:-1]:
			if create:
				try:
					os.mkdir(part, dir_fd=fd)
				except FileExistsError:
					pass
			child = os.open(part, flags, dir_fd=fd)
			os.close(fd)
			fd = child
		yield fd, parts[-1]
	finally:
		os.close(fd)
