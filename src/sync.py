"""Embedded by the Makefile. Only the receiver runs on the SSH host."""
import hashlib
import json
import os
import shlex
from pathlib import Path
import socket
import subprocess
import sys
import threading

RECEIVER = r'''
import fcntl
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

def stamp(path):
	try:
		st = path.lstat()
	except (FileNotFoundError, NotADirectoryError):
		return None
	if not stat.S_ISREG(st.st_mode):
		return None
	return [st.st_ino, st.st_size, st.st_ctime_ns, st.st_mtime_ns, st.st_mode]

source = sys.stdin.buffer
key, files, command = json.loads(source.readline())
if len(key) != 64 or any(c not in '0123456789abcdef' for c in key):
	sys.exit("distx: invalid workspace key")
base = private_dir(Path.home() / '.distx')
project = private_dir(private_dir(base / 'workspaces') / key)
lock = os.open(project / 'lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
fcntl.flock(lock, fcntl.LOCK_EX)
os.set_inheritable(lock, True)
root = private_dir(project / 'tree')
manifest = project / 'manifest.json'
old = json.loads(manifest.read_bytes()) if manifest.exists() else {}

# Compare both the saved content digest and the worker's current file identity.
needed = []
for name, info in files.items():
	record = old.get(name)
	if not record or info != record[0] or stamp(destination(name)) != record[1]:
		needed.append(name)
removed = old.keys() - files.keys()
print(json.dumps([needed, len(removed)]), flush=True)

# Receive all changes before touching the previous build tree.
with tempfile.TemporaryDirectory(dir=project) as staging:
	for index, name in enumerate(needed):
		_, executable, remaining = files[name]
		with open(Path(staging) / str(index), 'wb') as tmp:
			while remaining:
				data = source.read(min(remaining, 65536))
				if not data:
					sys.exit("distx: incomplete file transfer")
				tmp.write(data)
				remaining -= len(data)
			os.fchmod(tmp.fileno(), 0o700 if executable else 0o600)
	if source.read(1) != b'!':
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
os.chdir(root)
print('READY', flush=True)
try:
	os.execvp(command[0], command)
except OSError as e:
	print('distx:', e, file=sys.stderr)
	sys.exit(127 if isinstance(e, FileNotFoundError) else 126)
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

def send_file(stream, name, size, mtime):
	with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as f:
		before = os.fstat(f.fileno())
		if before.st_size != size or before.st_mtime_ns != mtime:
			sys.exit('distx: changed during scan: ' + name)
		while size:
			data = f.read(min(size, 65536))
			if not data:
				sys.exit('distx: truncated file: ' + name)
			stream.write(data)
			size -= len(data)
		if os.fstat(f.fileno()).st_ctime_ns != before.st_ctime_ns:
			sys.exit('distx: changed during transfer: ' + name)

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

def run():
	os.chdir(sys.argv[2])
	files, times = read_manifest(int(sys.argv[1]))
	host, verbose, *command = sys.argv[3:]
	if not host:
		for name, info in files.items():
			print(info[0], name, sep='  ')
		return 0

	key = hashlib.sha256(os.fsencode(socket.gethostname() + '\0' + os.getcwd())).hexdigest()
	ssh = ['ssh', '-T', '--', host, 'python3 -I -c ' + shlex.quote(RECEIVER)]
	with subprocess.Popen(ssh, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
		proc.stdin.write(json.dumps([key, files, command]).encode() + b'\n')
		proc.stdin.flush()
		reply = proc.stdout.readline()
		if not reply:
			sys.exit('distx: no workspace response. Check SSH and Python 3 on the host.')
		needed, removed = json.loads(reply)
		for name in needed:
			send_file(proc.stdin, name, files[name][2], times[name])
		proc.stdin.write(b'!')
		proc.stdin.flush()
		if proc.stdout.readline() != b'READY\n':
			sys.exit('distx: workspace synchronization failed')
		if verbose == '1':
			print(f'[distx] Sync: {len(needed)} sent, {len(files)-len(needed)} unchanged, '
				f'{removed} removed', file=sys.stderr)
		# Only command I/O follows the handshake. Keep stdin separate until then.
		writer = os.dup(proc.stdin.fileno())
		proc.stdin.close()
		threading.Thread(target=forward_input, args=(writer,), daemon=True).start()
		while True:
			chunk = proc.stdout.read1(65536)
			if not chunk:
				break
			sys.stdout.buffer.write(chunk)
			sys.stdout.buffer.flush()
		return proc.wait()

try:
	sys.exit(run())
except (OSError, ValueError, KeyError) as error:
	sys.exit(f'distx: workspace sync failed: {error}')
