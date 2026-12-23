"""Observe opens of eligible, pre-existing project files on Linux."""
import ctypes
import os
import select
import struct
import subprocess
import sys
import tempfile

OPEN = 0x20
DELETE_SELF = 0x400
MOVE_SELF = 0x800
OVERFLOW = 0x4000
IGNORED = 0x8000
ONLYDIR = 0x01000000
DONT_FOLLOW = 0x02000000
ISDIR = 0x40000000
EVENT = struct.Struct('iIII')

def checked(result, path=None):
	if result < 0:
		err = ctypes.get_errno()
		raise OSError(err, os.strerror(err), path)
	return result

def observe(libc, fd, files, command):
	dirs = {}
	for parent in {os.path.dirname(name) for name in files}:
		path = os.fsencode(parent or '.')
		mask = OPEN | DELETE_SELF | MOVE_SELF | ONLYDIR | DONT_FOLLOW
		wd = checked(libc.inotify_add_watch(fd, path, mask), path)
		if wd in dirs:
			sys.exit('distx: ambiguous input directory: ' + parent)
		dirs[wd] = parent

	opened = set()
	with subprocess.Popen(command) as child:
		while True:
			finished = child.poll() is not None
			if not select.select([fd], [], [], 0 if finished else 0.05)[0]:
				if finished:
					break
				continue
			block = os.read(fd, 256 * 1024)
			offset = 0
			while offset < len(block):
				wd, mask, _, size = EVENT.unpack_from(block, offset)
				offset += EVENT.size
				if mask & (OVERFLOW | IGNORED | DELETE_SELF | MOVE_SELF):
					sys.exit('distx: incomplete input trace (lost events or directory moved)')
				if mask & OPEN and not mask & ISDIR:
					leaf = os.fsdecode(block[offset:offset + size].rstrip(b'\0'))
					name = os.path.join(dirs[wd], leaf)
					if name in files:
						opened.add(name)
				offset += size
		if child.returncode:
			sys.exit(child.returncode if child.returncode > 0 else 128 - child.returncode)
	return opened

def main():
	manifest, output, *command = sys.argv[1:]
	with os.fdopen(int(manifest), 'rb') as source:
		files = set(os.fsdecode(source.read()).split('\0'))
		files.discard('')
	if os.path.lexists(output):
		sys.exit('distx: input list already exists: ' + output)
	libc = ctypes.CDLL(None, use_errno=True)
	fd = checked(libc.inotify_init1(os.O_CLOEXEC | os.O_NONBLOCK))
	try:
		opened = observe(libc, fd, files, command)
	finally:
		os.close(fd)
	if not opened or any('\n' in name for name in opened):
		sys.exit('distx: cannot record an empty list or a filename containing a newline')
	# A truncated list could silently omit required files on the next build.
	with tempfile.NamedTemporaryFile(dir=os.path.dirname(output) or '.') as stream:
		for name in sorted(opened):
			stream.write(os.fsencode(name) + b'\n')
		stream.flush()
		os.link(stream.name, output)
	print(f'[distx] Recorded {len(opened)} of {len(files)} files in {output}', file=sys.stderr)

if __name__ == '__main__':
	try:
		main()
	except OSError as error:
		sys.exit(f'distx: recording inputs: {error}')
