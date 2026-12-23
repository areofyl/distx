"""Mount a private read-only source tree for one foreground benchmark."""
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import signal
import stat
import subprocess
import sys
import tempfile
from time import monotonic, sleep

@contextmanager
def mounted(source):
	# Keep the mount outside the tree that gets recursively cleaned up.
	# Never remove anything but an empty mountpoint, even on unmount failure.
	root = Path(tempfile.mkdtemp(prefix='distx-src-')).resolve()
	pid = None
	try:
		pid = os.fork()
		if not pid:
			status = 1
			try:
				result = source.lib.source_mount(os.fsencode(root))
				if result == 0 and source.error is None:
					status = 0
				if source.error:
					print('filesystem:', source.error, file=sys.stderr, flush=True)
			finally:
				os._exit(status)
		deadline = monotonic() + 10
		while not os.path.ismount(root):
			if os.waitpid(pid, os.WNOHANG)[0]:
				pid = None
				raise RuntimeError('FUSE mount failed')
			if monotonic() >= deadline:
				raise RuntimeError('FUSE mount timed out')
			sleep(0.02)
		yield root
	finally:
		try:
			if os.path.ismount(root):
				unmount = ['umount'] if sys.platform.startswith('openbsd') else ['fusermount3', '-u']
				subprocess.run([*unmount, root], check=True, stdout=sys.stderr, timeout=10)
		finally:
			if pid:
				deadline = monotonic() + 5
				while True:
					child, status = os.waitpid(pid, os.WNOHANG)
					if child:
						break
					if monotonic() >= deadline:
						os.kill(pid, signal.SIGKILL)
						_, status = os.waitpid(pid, 0)
						break
					sleep(0.02)
			root.rmdir()
			if pid and status:
				raise RuntimeError('filesystem server failed')

def check_file(root, name, metadata_only):
	path = root / name
	info = path.stat()
	siblings = os.listdir(path.parent)
	if path.name not in siblings:
		raise RuntimeError('file not listed')
	subprocess.run(['/bin/sh', '-c', 'test -f "$1"', 'probe', path], check=True)
	result = dict(size=info.st_size, executable=bool(info.st_mode & 0o111),
		mtime_ns=info.st_mtime_ns, siblings=len(siblings))
	if not metadata_only:
		first = subprocess.check_output(['/bin/cat', path])
		if path.read_bytes() != first:
			raise RuntimeError('mounted reads differ')
		result['sha256'] = hashlib.sha256(first).hexdigest()
	return result

def build(root, command, result):
	# Only the source is mounted. All generated files belong to the scratch build.
	from files import parent
	with tempfile.TemporaryDirectory() as out:
		env = dict(os.environ, DISTX_SOURCE=str(root))
		start = monotonic()
		subprocess.run(command, cwd=out, env=env, stdin=subprocess.DEVNULL,
			stdout=sys.stderr, check=True)
		elapsed = monotonic() - start
		with parent(out, result) as (fd, leaf):
			flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
			with os.fdopen(os.open(leaf, flags, dir_fd=fd), 'rb') as stream:
				if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
					raise ValueError('expected a regular output')
				digest = hashlib.sha256()
				while block := stream.read(65536):
					digest.update(block)
				return dict(sha256=digest.hexdigest(), size=stream.tell(), build_s=round(elapsed, 4))
