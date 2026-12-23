"""Drive workspace sync over one-shot SSH or a persistent connection."""
from contextlib import nullcontext
import hashlib
import json
import os
from select import select
import shlex
from pathlib import Path
import socket
import subprocess
import sys
import re
import struct
import threading
from time import perf_counter
import zlib

from . import storage
from .artifacts import ArtifactCache, InstalledOutputs, local_artifacts, output_path, receive_outputs, report_time
from .changes import local_build
from .transfer import BLOCK, SIZE, compression_mode, read_exact, send_blocks

def read_manifest(fd):
	with os.fdopen(fd, 'rb') as stream:
		files = json.loads(os.fsdecode(stream.read()))
	# Strip local-only timestamps before comparing or sending the manifest.
	times, inputs = {}, set()
	for name, info in files.items():
		seconds, nanos, selected = info.pop()
		times[name] = (seconds, nanos)
		if selected:
			inputs.add(name)
	return files, times, inputs

def send_file(stream, name, size, mtime, compress):
	with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as f:
		before = os.fstat(f.fileno())
		seconds, nanos = mtime
		if before.st_size != size or before.st_mtime_ns != seconds * 10**9 + nanos:
			sys.exit('distx: changed during scan: ' + name)
		sent = send_blocks(f, stream, size, compress)
		if os.fstat(f.fileno()).st_ctime_ns != before.st_ctime_ns:
			sys.exit('distx: changed during transfer: ' + name)
	return sent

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

def ssh_command(host, receiver):
	return ['ssh', '-T', '--', host, 'python3 -I -c ' + shlex.quote(receiver)]

def remote_cargo(host):
	override = os.environ.get('DISTX_REMOTE_CARGO')
	if override:
		return override
	path = Path.home() / '.distx' / 'cargo.json'
	try:
		tools = json.loads(path.read_text(encoding='utf-8'))
	except FileNotFoundError:
		return 'cargo'
	except ValueError as error:
		raise ValueError(f'{path}: {error}') from error
	if not isinstance(tools, dict):
		raise ValueError(f'{path}: expected a map of SSH hosts to Cargo executables')
	tool = tools.get(host, 'cargo')
	if not isinstance(tool, str) or not tool.strip() or '\0' in tool:
		raise ValueError(f'{path}: expected a Cargo executable for {host}')
	return tool

def workspace(manifest, host, flags, output, command, receiver, worker=None, client=None, cache=None):
	verbose = bool(flags & 1)
	profile = bool(flags & 2)
	discover = bool(flags & 8)
	if profile:
		start = perf_counter()
	files, times, inputs = read_manifest(manifest)
	if output:
		output = str(output_path(output))
		files.pop(output, None)
		known, stamps = local_artifacts([output], output, False, cache, verbose)
	automatic = bool(flags & 16)
	cargo = (automatic and Path(command[0]).name == 'cargo' and command[1:2] == ['build']
		and not any(arg.startswith('--message-format') for arg in command))
	key = hashlib.sha256(os.fsencode(socket.gethostname() + '\0' + os.getcwd())).hexdigest()
	# Previously returned binaries in the project root must not be uploaded
	# as sources on the next sync, even when the caller switches commands.
	installed = InstalledOutputs(key, files, automatic, inputs)
	if not automatic:
		installed = None
	compress = compression_mode('zstd') if os.environ.get('DISTX_COMPRESS') != '0' else None
	kib = int(os.environ.get('DISTX_DOWNLOAD_KIB', '0'))
	if profile and kib:
		print(f'[distx] Artifact download limit: {kib} KiB/s', file=sys.stderr)
	connection = nullcontext(worker) if worker else subprocess.Popen(
		ssh_command(host, receiver), stdin=subprocess.PIPE, stdout=subprocess.PIPE)
	with connection as proc:
		if verbose and worker is not None:
			print('[distx] Transport: persistent workspace worker', file=sys.stderr)
		version = hashlib.sha256(receiver.encode()).hexdigest() if worker is not None else ''
		# Only skip the follow-up when we already know the output path and
		# the command has no input. Redirected files keep their normal framing.
		inline = None
		if worker is not None and output and (os.isatty(0) or os.path.samestat(
				os.fstat(0), os.stat(os.devnull))):
			inline = known
		update = files
		if worker is not None:
			# Exclude mtimes and sort paths so only build inputs affect the digest.
			payload = json.dumps(files, sort_keys=True, separators=(',', ':')).encode()
			client.sendall(struct.pack('!I', len(payload)) + payload)
			digest = client.recv(32, socket.MSG_WAITALL)
			if len(digest) != 32:
				sys.exit('distx: missing manifest digest')
			snapshot = bytes.fromhex(key) + digest
			update = cache.manifest_update(snapshot, files, payload)
		# Detect Cargo artifacts using the original command. A wrapper can have
		# any name, and its path must be part of the worker's output reuse key.
		if command[0] == 'cargo' and len(command) > 1 and command[1] in ('build', 'check'):
			try:
				command[0] = remote_cargo(host)
			except (OSError, ValueError) as error:
				print(f'distx: {error}', file=sys.stderr)
				return 1
			if verbose:
				print(f'[distx] Remote Cargo: {command[0]}', file=sys.stderr)
		reuse = bool(flags & 4) and inline is not None
		if reuse and Path(command[0]).name in ('make', 'gmake'):
			# Explicit rebuilds always run, including combined short options.
			if any(arg == '--always-make' or re.match(r'^-[^-]*B', arg) for arg in command[1:]):
				reuse = False
		header = [key, update, command, output, cargo, compress, version, inline, profile, reuse, kib,
			discover, automatic and not cargo]
		proc.stdin.write(json.dumps(header).encode() + b'\n')
		if worker is not None:
			proc.stdin.write(digest)
		proc.stdin.flush()
		reply = proc.stdout.readline()
		if not reply:
			sys.exit('distx: no workspace response. Check SSH and Python 3 on the host.')
		response = json.loads(reply)
		manifest_retry = worker is not None and response == ['manifest']
		if manifest_retry:
			update = files
			proc.stdin.write(payload + b'\n')
			proc.stdin.flush()
			response = json.loads(proc.stdout.readline())
		if response[0] == 'error':
			sys.exit(response[1])
		needed, removed, candidates, selected = response
		if selected != compress and not (compress == 'zstd' and selected == 'zlib'):
			sys.exit('distx: invalid workspace compression mode')
		compress = selected
		if verbose:
			print(f'[distx] Full-file compression: {compress or "off"}', file=sys.stderr)
		if inline is None:
			if not output:
				known, stamps = local_artifacts(candidates, output, cargo, cache, verbose, installed)
			proc.stdin.write(json.dumps(known).encode() + b'\n')
		sent = 0
		for name in needed:
			sent += send_file(proc.stdin, name, files[name][2], times[name], compress)
		if needed or inline is None:
			proc.stdin.write(b'!')
		if worker is not None and inline is None:
			if not os.isatty(0):
				while True:
					data = os.read(0, BLOCK)
					if not data:
						break
					proc.stdin.write(SIZE.pack(len(data)))
					proc.stdin.write(data)
			proc.stdin.write(SIZE.pack(0))
		proc.stdin.flush()
		reply = proc.stdout.readline()
		if reply != b'READY\n':
			if reply.startswith(b'["error",'):
				sys.exit(json.loads(reply)[1])
			sys.exit('distx: workspace synchronization failed')
		storage.remember_origin(key)
		if worker is not None and update is not None:
			cache.remember_manifest(snapshot, payload)
		if profile:
			report_time('Workspace sync', perf_counter() - start)
		if verbose:
			if update is None:
				print('[distx] Reused workspace manifest (32-byte digest)', file=sys.stderr)
			elif isinstance(update, list):
				print(f'[distx] Manifest delta: {len(update[1])} updated, {len(update[2])} removed',
					file=sys.stderr)
			print(f'[distx] Sync: {len(needed)} sent, {len(files)-len(needed)} unchanged, '
				f'{removed} removed', file=sys.stderr)
			if inline is not None and not needed and not manifest_retry:
				print('[distx] Sync and build sent in one request', file=sys.stderr)
			if needed:
				total = sum(files[name][2] for name in needed)
				print(f'[distx] Uploaded {sent} bytes for {total} bytes', file=sys.stderr)
		if worker is None:
			# Forward stdin only after the receiver has consumed the workspace.
			writer = os.dup(proc.stdin.fileno())
			proc.stdin.close()
			threading.Thread(target=forward_input, args=(writer,), daemon=True).start()
		return receive_outputs(proc, output, verbose or automatic, stamps,
			client, cache, profile, compress, installed)

def receive_fd(sock, allow_eof=False):
	tag, fds, _, _ = socket.recv_fds(sock, 1, 1)
	if allow_eof and not tag:
		return None
	if tag != b'W' or len(fds) != 1:
		raise ValueError('missing workspace descriptor')
	return fds[0]

def local_request(client, host, worker, cache, receiver):
	client.sendall(b'W')
	for target in range(3):
		fd = receive_fd(client)
		os.dup2(fd, target)
		os.close(fd)
	manifest = receive_fd(client)
	with client.makefile('rb') as stream:
		mask, flags, size = stream.readline().split()
		fields = read_exact(stream, int(size)).split(b'\0')
	cwd, output, *fields = fields
	end = fields.index(b'')
	if len(fields) < end + 3 or fields[-1]:
		raise ValueError('truncated workspace request')
	os.chdir(cwd)
	os.umask(int(mask))
	os.environb.clear()
	os.environb.update(entry.split(b'=', 1) for entry in fields[:end])
	command = [os.fsdecode(arg) for arg in fields[end+1:-1]]
	return workspace(manifest, host, int(flags), os.fsdecode(output), command, receiver, worker, client, cache)

def serve(host, receiver):
	cache = ArtifactCache()
	ssh = ssh_command(host, receiver)
	ssh[-1] += ' ' + hashlib.sha256(receiver.encode()).hexdigest()
	# Only the child touches the SSH streams. Fork after imports so requests
	# share startup costs while cwd, stdio and environment stay private.
	with socket.socket(fileno=0) as broker, subprocess.Popen(
			ssh, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as worker:
		while True:
			# EOF or unsolicited output means the remote stream is no longer usable.
			readable, _, _ = select([broker, worker.stdout], [], [])
			if worker.stdout in readable:
				break
			fd = receive_fd(broker, allow_eof=True)
			if fd is None:
				break
			with socket.socket(fileno=fd) as client:
				pid = os.fork()
				if pid == 0:
					try:
						status = local_request(client, host, worker, cache, receiver)
						client.sendall(bytes([status]))
						os._exit(0)
					except BaseException as error:
						# Never unwind the parent's Popen context in the child.
						try:
							print(f'distx: workspace helper: {error}', file=sys.stderr, flush=True)
						finally:
							os._exit(1)
			if os.waitpid(pid, 0)[1]:
				# A partial response cannot be used for another build.
				return 1
			broker.sendall(b'K')
	return 0

def main(receiver):
	try:
		if sys.argv[1] == '--storage':
			def invoke(host, request):
				ssh = ssh_command(host, receiver)
				ssh[-1] += ' --storage'
				result = subprocess.run(ssh, input=json.dumps(request).encode(), stdout=subprocess.PIPE)
				if result.returncode:
					sys.exit(result.returncode)
				return json.loads(result.stdout)
			sys.exit(storage.command(sys.argv[2:], invoke))
		if sys.argv[1] == '--local':
			sys.exit(local_build(sys.argv[2:]))
		if sys.argv[1] == '--serve':
			sys.exit(serve(sys.argv[2], receiver))
		host, flags, output, *command = sys.argv[2:]
		sys.exit(workspace(int(sys.argv[1]), host, int(flags), output, command, receiver))
	except (OSError, ValueError, KeyError, zlib.error) as error:
		sys.exit(f'distx: workspace sync failed: {error}')
