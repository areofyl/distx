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

def lookup(conn, root, available, fetched):
	conn.settimeout(10)
	packet = bytearray()
	while not packet.endswith(b'\0'):
		block = conn.recv(8192)
		if not block or len(packet) + len(block) > 8192:
			return False
		packet.extend(block)
	path = os.path.normpath(os.fsdecode(bytes(packet[:-1])))
	if not path.startswith(root + '/'):
		return False
	name = path[len(root) + 1:]
	if name not in available:
		return False
	# Multiple processes can miss the same input before the first reply.
	if name not in fetched:
		print(json.dumps(['fetch', name]), flush=True)
		install(root, name)
		fetched.add(name)
	return True

def execute(root, listener, library, command, available, fetched):
	env = dict(os.environ, LD_PRELOAD=str(library), DISTX_PROBE_SOCKET=listener.getsockname())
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
					found = lookup(conn, root, available, fetched)
					try:
						conn.sendall(b'Y' if found else b'N')
					except BrokenPipeError:
						pass
		except BaseException:
			child.kill()
			raise
	return child.returncode, probes, monotonic() - start

def main():
	names, seed, command, result = json.loads(receive(sys.stdin.buffer))
	available = set(names)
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
			status, probes, elapsed = execute(str(root), listener, library, command, available, fetched)
		digest = None
		if not status and result:
			with parent(root, result) as (fd, leaf):
				with os.fdopen(os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd), 'rb') as output:
					digest = hashlib.sha256(output.read()).hexdigest()
		print(json.dumps(['done', status, probes, round(elapsed, 4), digest]), flush=True)

if __name__ == '__main__':
	main()
