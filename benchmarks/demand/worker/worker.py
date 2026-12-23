"""Run a trusted benchmark command once in a disposable worker tree."""
import hashlib
import json
import os
from pathlib import Path
import select
import socket
import subprocess
import sys
import tempfile
from time import monotonic

from files import parent, receive

def install(root, name):
	data = receive(sys.stdin.buffer)
	with parent(root, name, create=True) as (fd, leaf):
		flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
		with os.fdopen(os.open(leaf, flags, 0o700 if data[0] else 0o600, dir_fd=fd), 'wb') as out:
			out.write(data[1:])

def catalog(names):
	# Index direct children only. Listing the root must not fetch the tree.
	folders = {}
	for name in names:
		folder, _, _ = name.rpartition('/')
		folders.setdefault(folder, []).append(name)
	children = {}
	for folder in folders:
		while folder:
			base, _, _ = folder.rpartition('/')
			entries = children.setdefault(base, set())
			if folder in entries:
				break
			entries.add(folder)
			folder = base
	return folders, children

def lookup(conn, root, available, fetched, index):
	conn.settimeout(10)
	kind = conn.recv(1)
	packet = bytearray()
	while not packet.endswith(b'\0'):
		block = conn.recv(8192)
		if not block or len(packet) + len(block) > 8192:
			return False
		packet.extend(block)
	path = os.path.normpath(os.fsdecode(bytes(packet[:-1])))
	if path != root and not path.startswith(root + '/'):
		return False
	name = path[len(root) + 1:]
	if kind == b'D' and index:
		folders, children = index
		if name not in folders and name not in children:
			return False
		for folder in children.get(name, ()):
			with parent(root, folder + '/leaf', create=True):
				pass
		wanted = folders.get(name, ())
	elif kind == b'F' and name in available:
		wanted = [name]
	else:
		return False

	# Multiple processes can miss the same input before the first reply.
	missing = [entry for entry in wanted if entry not in fetched]
	if missing:
		print(json.dumps(['fetch', missing]), flush=True)
		for entry in missing:
			install(root, entry)
		fetched.update(missing)
	return True

def execute(root, listener, library, command, available, fetched, index):
	env = dict(os.environ, LD_PRELOAD=str(library), DISTX_PROBE_SOCKET=listener.getsockname())
	env.pop('DISTX_PROBE_LISTINGS', None)
	if index:
		env['DISTX_PROBE_LISTINGS'] = '1'
	start = monotonic()
	probes = 0
	with subprocess.Popen(command, cwd=root, env=env, stdin=subprocess.DEVNULL,
			stdout=sys.stderr) as child:
		try:
			while child.poll() is None:
				if not select.select([listener], [], [], 0.025)[0]:
					continue
				with listener.accept()[0] as conn:
					probes += 1
					found = lookup(conn, root, available, fetched, index)
					try:
						conn.sendall(b'Y' if found else b'N')
					except BrokenPipeError:
						pass
		except BaseException:
			child.kill()
			raise
	return child.returncode, probes, monotonic() - start

def main():
	names, seed, command, result, listings = json.loads(receive(sys.stdin.buffer))
	available = set(names)
	index = catalog(names) if listings else None
	with tempfile.TemporaryDirectory(dir='.') as work, tempfile.TemporaryDirectory(dir='/tmp') as ipc:
		base = Path(work).resolve()
		library = base / 'probe.so'
		build = ['cc', '-shared', '-O2', '-fPIC', 'probe.c', '-o', str(library)]
		if sys.platform.startswith('linux'):
			build.append('-ldl')
		subprocess.run(build, check=True, stdout=sys.stderr)
		root = base / 'tree'
		root.mkdir()
		for name in seed:
			install(root, name)
		fetched = set(seed)
		with socket.socket(socket.AF_UNIX) as listener:
			listener.bind(ipc + '/requests')
			listener.listen(128)
			status, probes, elapsed = execute(str(root), listener, library, command, available, fetched, index)
		digest = None
		if not status and result:
			with parent(root, result) as (fd, leaf):
				with os.fdopen(os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd), 'rb') as output:
					digest = hashlib.sha256(output.read()).hexdigest()
		print(json.dumps(['done', status, probes, round(elapsed, 4), digest]), flush=True)

if __name__ == '__main__':
	main()
