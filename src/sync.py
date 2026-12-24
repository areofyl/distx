"""Drive workspace sync over one-shot SSH or a persistent connection."""
from contextlib import contextmanager, nullcontext
import hashlib
import json
import os
from select import select
import shlex
from pathlib import Path
import socket
import subprocess
import sys
import threading
from time import perf_counter
import zlib

from . import storage
from .artifacts import artifact_stamp, ArtifactCache, InstalledOutputs, local_artifacts, output_path, receive_outputs, report_time
from .changes import local_build
from .hooks import adapters
from .messages import MODES, Request, invalid_links, parse_reply
from .transfer import BLOCK, SIZE, compression_mode, fingerprint, read_exact, send_blocks

def open_input(name):
	# Recheck the entire relative path when reopening a scanned file for upload.
	*parents, leaf = name.split('/')
	fd = None
	try:
		for part in parents:
			next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
			if fd is not None:
				os.close(fd)
			fd = next_fd
		return os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
	finally:
		if fd is not None:
			os.close(fd)

@contextmanager
def scanned_file(name, identity):
	with os.fdopen(open_input(name), 'rb') as f:
		if artifact_stamp(os.fstat(f.fileno())) != identity:
			sys.exit('distx: changed during scan: ' + name)
		yield f
		if artifact_stamp(os.fstat(f.fileno())) != identity or artifact_stamp(os.lstat(name)) != identity:
			sys.exit('distx: changed during transfer: ' + name)

def workspace_key():
	return hashlib.sha256(os.fsencode(socket.gethostname() + '\0' + os.getcwd())).hexdigest()

def read_local(fd):
	with os.fdopen(fd, 'rb') as stream:
		return json.loads(os.fsdecode(stream.read()))

def unpack_links(files):
	links = {name: info for name, info in files.items() if isinstance(info, dict)}
	for name, info in links.items():
		files[name] = info['link']
	return links

def filter_links(files, links, warn):
	for name in invalid_links(files):
		message = ('[distx] Skipped symlink ' + json.dumps(name) + ' -> ' + json.dumps(files[name])
			+ ' (target must resolve to a synced regular file inside the project)')
		if links[name]['required']:
			sys.exit(message)
		if warn:
			print(message, file=sys.stderr)
		del files[name]

def prepare_inputs(files, preview=False):
	identities, inputs = {}, set()
	for name, info in files.items():
		if isinstance(info, str):
			continue
		dev, ino, mode, sec, ns, csec, cns, selected = info.pop()
		identities[name] = (dev, ino, mode, info[2], sec * 10**9 + ns, csec * 10**9 + cns)
		if not info[0]:
			with scanned_file(name, identities[name]) as f:
				info[0] = fingerprint(f)
		elif not preview:
			info[0] = "b3-" + info[0]
		if selected:
			inputs.add(name)
	return identities, inputs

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

def workspace(manifest, host, receiver, worker=None, client=None, cache=None):
	start = perf_counter()
	request = read_local(manifest)
	mode = request['mode']
	if mode not in MODES:
		sys.exit('distx: unknown workspace output mode')
	verbose = request['verbose']
	profile = request['profile']
	generic = adapters is None or request['generic']
	automatic = mode == 'auto'
	command = request['command']
	files = request['files']
	links = unpack_links(files)
	identities, inputs = prepare_inputs(files)
	inputs.update(name for name, info in links.items() if info['selected'])
	outputs = [str(output_path(name)) for name in request['outputs']]
	requested = set(outputs)
	if outputs:
		if len(requested) != len(outputs):
			sys.exit('distx: duplicate output path')
		for name in outputs:
			if any(str(parent) in requested for parent in Path(name).parents):
				sys.exit('distx: conflicting output paths: ' + name)
			files.pop(name, None)
		known, stamps = local_artifacts(outputs, requested, cache, verbose)
	key = workspace_key()
	# Previously returned binaries in the project root must not be uploaded
	# as sources on the next sync, even when the caller switches commands.
	installed = InstalledOutputs(key, files, inputs)
	filter_links(files, links, verbose)
	if not automatic and not requested:
		installed = None
	compress = compression_mode('zstd') if os.environ.get('DISTX_COMPRESS') != '0' else None
	kib = request['kib']
	if profile and kib:
		print(f'[distx] Artifact download limit: {kib} KiB/s', file=sys.stderr)
	connection = nullcontext(worker) if worker else subprocess.Popen(
		ssh_command(host, receiver), stdin=subprocess.PIPE, stdout=subprocess.PIPE)
	with connection as proc:
		if verbose and worker is not None:
			print('[distx] Transport: persistent workspace worker', file=sys.stderr)
		version = hashlib.sha256(receiver.encode()).hexdigest() if worker is not None else ''
		# Only skip the follow-up when we already know the output paths and
		# the command has no input. Redirected files keep their normal framing.
		empty_stdin = (worker is not None and os.isatty(0)) or os.path.samestat(
			os.fstat(0), os.stat(os.devnull))
		inline = known if worker is not None and outputs and empty_stdin else None
		# Never read ahead on a command's input stream just to predict outputs.
		remember = mode in ('auto', 'report') and empty_stdin
		update = files
		if worker is not None or remember:
			# Exclude mtimes and sort paths so only build inputs affect the digest.
			payload = json.dumps(files, sort_keys=True, separators=(',', ':')).encode()
			digest = hashlib.sha256(payload).digest()
		if worker is not None:
			snapshot = bytes.fromhex(key) + digest
			update = cache.manifest_update(snapshot, files, payload)
		parser = None
		if not generic:
			try:
				parser = adapters.prepare(command, host, automatic, verbose)
			except (OSError, ValueError) as error:
				print(f'distx: {error}', file=sys.stderr)
				return 1
			if mode == 'reuse' and adapters.force_build(command):
				mode = 'explicit'
		header = Request(key=key, files=update, command=command, requested=outputs, parser=parser,
			compress=compress, version=version, local_outputs=inline, profile=profile,
			mode=mode, kib=kib, generic=generic, product_inputs=digest.hex() if remember else None)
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
		if isinstance(response, list) and len(response) == 2 and response[0] == 'error':
			sys.exit(response[1])
		plan = parse_reply(response, files)
		needed = plan.uploads
		if plan.compress != compress and not (compress == 'zstd' and plan.compress == 'zlib'):
			sys.exit('distx: invalid workspace compression mode')
		compress = plan.compress
		if verbose:
			print(f'[distx] Full-file compression: {compress or "off"}', file=sys.stderr)
		if inline is None:
			if not outputs:
				known, stamps = local_artifacts(plan.candidates, requested, cache, verbose, installed)
			proc.stdin.write(json.dumps(known).encode() + b'\n')
		sent = 0
		for name in needed:
			with scanned_file(name, identities[name]) as f:
				address, _, size = files[name]
				sent += send_blocks(f, proc.stdin, size, compress, verify=address.startswith('b3-'))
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
			unchanged = len(files) - len(needed) - plan.reused
			reuse_label = 'updated without upload' if links else 'reused by content'
			print(f'[distx] Sync: {len(needed)} sent, {unchanged} unchanged, '
				f'{plan.removed} removed, {plan.reused} {reuse_label}', file=sys.stderr)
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
		return receive_outputs(proc, requested, verbose or automatic, stamps,
			client, cache, profile, compress, installed, persistent=worker is not None)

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
		mask, size = stream.readline().split()
		cwd, *environment, end = read_exact(stream, int(size)).split(b'\0')
	if end:
		raise ValueError('truncated workspace environment')
	os.chdir(cwd)
	os.umask(int(mask))
	os.environb.clear()
	os.environb.update(entry.split(b'=', 1) for entry in environment)
	return workspace(manifest, host, receiver, worker, client, cache)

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
		if sys.argv[1] == '--preview':
			os.chdir(sys.argv[2])
			files = read_local(0)
			links = unpack_links(files)
			names_only = sys.argv[3:] == ['--print0']
			if names_only:
				selected = {name for name, explicit in files.items() if explicit and not isinstance(explicit, str)}
			else:
				_, selected = prepare_inputs(files, preview=True)
			selected.update(name for name, info in links.items() if info['selected'])
			InstalledOutputs(workspace_key(), files, selected)
			filter_links(files, links, True)
			if names_only:
				for name in files:
					sys.stdout.buffer.write(os.fsencode(name) + b'\0')
			else:
				for name, info in files.items():
					digest = hashlib.sha256(os.fsencode(info)).hexdigest() if isinstance(info, str) else info[0]
					print(digest, name, sep='  ')
			return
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
		manifest, guard, host = sys.argv[1:]
		sys.exit(workspace(int(manifest), host, receiver, client=int(guard)))
	except (OSError, ValueError, KeyError, zlib.error) as error:
		sys.exit(f'distx: workspace sync failed: {error}')
