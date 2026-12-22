"""Embedded by the Makefile. Only the receiver runs on the SSH host."""
import hashlib
import json
import os
import shlex
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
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
key, files, command, output, cargo = json.loads(source.readline())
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
# Commands returning artifacts use length-prefixed stdout and file records.
def relay(data):
	print(json.dumps(['stdout', len(data)]), flush=True)
	sys.stdout.buffer.write(data)
	sys.stdout.buffer.flush()

def build():
	if not output and not cargo:
		os.execvp(command[0], command)
	import subprocess
	artifacts = {output} if output else set()
	if cargo:
		command.insert(2, '--message-format=json-render-diagnostics')
	with subprocess.Popen(command, stdout=subprocess.PIPE) as child:
		if cargo:
			for line in child.stdout:
				try:
					record = json.loads(line)
				except ValueError:
					relay(line)
					continue
				if record.get('reason') != 'compiler-artifact' or not record.get('executable'):
					continue
				if not set(record['target']['kind']).intersection(('bin', 'example')):
					continue
				name = os.path.relpath(record['executable'], root)
				if name.startswith('target/'):
					artifacts.add(name)
				else:
					print('distx: skipping binary outside target/. Use --output for a custom path.', file=sys.stderr)
		else:
			while True:
				data = child.stdout.read1(65536)
				if not data:
					break
				relay(data)
		status = child.wait()
		if status:
			sys.exit(status if status > 0 else 128 - status)

	for name in sorted(artifacts):
		path = destination(name)
		info = stamp(path)
		if not info:
			sys.exit('distx: missing or unsafe output: ' + name)
		with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as f:
			size = info[1]
			print(json.dumps(['file', name, size, bool(info[4] & 0o111)]), flush=True)
			while size:
				data = f.read(min(size, 65536))
				if not data:
					sys.exit('distx: truncated output: ' + name)
				sys.stdout.buffer.write(data)
				size -= len(data)
		if stamp(path) != info:
			sys.exit('distx: output changed during transfer: ' + name)
	print(json.dumps(['done']), flush=True)

try:
	build()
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

def output_path(name):
	path = Path(name)
	if (not name or path.is_absolute() or not path.name or '..' in path.parts or
		'.git' in path.parts or '.distx' in path.parts):
		sys.exit('distx: expected a workspace-relative output file: ' + name)
	if any(p.is_symlink() for p in (path, *path.parents)) or (path.exists() and not path.is_file()):
		sys.exit('distx: unsafe output path: ' + name)
	return path

def copy_record(stream, dest, size):
	if not isinstance(size, int) or size < 0:
		sys.exit('distx: invalid output size')
	while size:
		data = stream.read(min(size, 65536))
		if not data:
			sys.exit('distx: truncated build output')
		dest.write(data)
		size -= len(data)
	dest.flush()

def receive_outputs(proc, output, verbose):
	# Stage beside the destination. A failed command or SSH connection must
	# leave the last successful build untouched.
	pending = {}
	try:
		while True:
			line = proc.stdout.readline()
			if not line:
				status = proc.wait()
				if not status:
					sys.exit('distx: incomplete build response')
				return status
			kind, *args = json.loads(line)
			if kind == 'stdout':
				copy_record(proc.stdout, sys.stdout.buffer, *args)
			elif kind == 'file':
				name, size, executable = args
				path = output_path(name)
				expected = name == output if output else path.parts[0] == 'target'
				if path in pending or not expected:
					sys.exit('distx: unexpected output: ' + name)
				path.parent.mkdir(parents=True, exist_ok=True)
				with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
					pending[path] = tmp.name
					copy_record(proc.stdout, tmp, size)
					os.fchmod(tmp.fileno(), 0o700 if executable else 0o600)
			elif kind == 'done':
				break
			else:
				sys.exit('distx: invalid build response')
		if proc.stdout.read(1) or (output and not pending):
			sys.exit('distx: invalid build output')
		status = proc.wait()
		if status:
			return status
		for path, tmp in pending.items():
			os.replace(tmp, path)
			if verbose:
				print(f'[distx] Retrieved {path}', file=sys.stderr)
		return 0
	finally:
		for tmp in pending.values():
			try:
				os.unlink(tmp)
			except FileNotFoundError:
				pass

def run():
	os.chdir(sys.argv[2])
	files, times = read_manifest(int(sys.argv[1]))
	host, verbose, output, *command = sys.argv[3:]
	if not host:
		for name, info in files.items():
			print(info[0], name, sep='  ')
		return 0

	if output:
		output = str(output_path(output))
		files.pop(output, None)
	cargo = (not output and Path(command[0]).name == 'cargo' and command[1:2] == ['build']
		and not any(arg.startswith('--message-format') for arg in command))
	key = hashlib.sha256(os.fsencode(socket.gethostname() + '\0' + os.getcwd())).hexdigest()
	ssh = ['ssh', '-T', '--', host, 'python3 -I -c ' + shlex.quote(RECEIVER)]
	with subprocess.Popen(ssh, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
		proc.stdin.write(json.dumps([key, files, command, output, cargo]).encode() + b'\n')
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
		# Forward stdin only after the receiver has consumed the workspace.
		writer = os.dup(proc.stdin.fileno())
		proc.stdin.close()
		threading.Thread(target=forward_input, args=(writer,), daemon=True).start()
		if output or cargo:
			return receive_outputs(proc, output, verbose == '1')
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
