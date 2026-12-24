"""Coordinate workspace requests and keep caches local to one worker session."""
from contextlib import ExitStack, contextmanager
import json
import shutil
import subprocess
import sys
from time import perf_counter
import zlib

from . import storage
from .cas import Inputs
from .command import Build, read_stdin, relay
from .messages import Reply, parse_request
from .outputs import matches_result, remember_signatures, send_outputs, snapshot_bases
from .transfer import compression_mode, read_exact
from .tree import Manifest, Workspace

@contextmanager
def staging(project):
	# Only the workspace lock holder can be receiving inputs. A killed
	# worker may have left a partial upload here on the previous attempt.
	path = project / 'incoming'
	if path.exists():
		shutil.rmtree(path)
	path.mkdir(mode=0o700)
	try:
		yield path
	finally:
		shutil.rmtree(path)

class Session:
	def __init__(self, source, version):
		self.source = source
		self.version = version
		self.persistent = version is not None
		self.manifest = None
		self.last_result = None
		self.signatures = {}

	def handle(self, line):
		request = parse_request(json.loads(line))
		if self.persistent and request.version != self.version:
			sys.exit('distx: workspace worker changed. Disconnect and reconnect to update it.')
		storage.check_key(request.key)
		project = storage.private_dir(storage.workspaces() / request.key)
		with ExitStack() as stack:
			stack.enter_context(storage.workspace_lock(project, create=True))
			self.run(Workspace(project), request, stack)

	def run(self, tree, request, stack):
		timings = dict(snapshot=0, check=0, chunks=0, compression=0) if request.profile else None
		digest = read_exact(self.source, 32) if self.persistent else None
		files, old = tree.read_manifest(request.files, digest, self.manifest, self.source)
		if request.profile:
			start = perf_counter()
		needed, removed = tree.validate(files, old)
		if request.profile:
			timings['validation'] = perf_counter() - start

		build = Build(tree, request)
		compress = compression_mode(request.compress)
		local = request.local_outputs
		# An inline output map (even an empty one) also promises empty stdin.
		inline = local is not None
		with staging(tree.project) as directory:
			if request.profile:
				start = perf_counter()
			fresh = tree.stage_tree(directory, files, old)
			if request.profile:
				timings['install'] = perf_counter() - start
				start = perf_counter()
			inputs = Inputs(tree.project, directory, files, needed, fresh)
			if request.profile:
				timings['lookup'] = perf_counter() - start
			reply = Reply(uploads=inputs.uploads, removed=len(removed), candidates=build.candidates,
				compress=compress, reused=len(needed) - len(inputs.uploads))
			print(json.dumps(reply), flush=True)
			if not inline:
				local = json.loads(self.source.readline())
			cache_update = remember_signatures(self.signatures, local) if self.persistent else None
			# Receive all changes before touching the previous build tree.
			inputs.receive(self.source, compress, inline, timings)
			if request.profile:
				start = perf_counter()
			current = tree.install(files, old, inputs, removed)
			if request.profile:
				timings['install'] += perf_counter() - start
		if self.persistent:
			self.manifest = Manifest(tree.identity(digest), files, current)

		# Only the immediately preceding successful request can be reused.
		result_key = None
		if request.mode == 'reuse' and self.persistent and inline and len(request.requested) == 1:
			output = request.requested[0]
			result_key = (self.manifest.identity, request.command, output)
			if (not needed and not removed and local.get(output) and self.last_result
					and self.last_result[0] == result_key
					and matches_result(tree, output, self.last_result[1], local[output])):
				print('READY', flush=True)
				print(json.dumps(['reused', output]))
				print(json.dumps(['done', 0, cache_update, timings]), flush=True)
				return

		previous = snapshot_bases(tree, local, timings) if compress and local else {}
		print('READY', flush=True)
		command_input = subprocess.DEVNULL if inline else None
		if self.persistent and not inline:
			command_input = read_stdin(self.source, stack)
		status = build.run(command_input, files)
		self.last_result = None
		if not status:
			sent = send_outputs(tree, build.artifacts, local, previous, compress, request.kib, timings)
			if result_key is not None:
				_, info = sent[output]
				self.last_result = result_key, info
		storage.enforce(tree.project, relay)
		print(json.dumps(['done', status, cache_update, timings]), flush=True)

def main():
	source = sys.stdin.buffer
	if sys.argv[1:] == ['--storage']:
		action, value, apply = json.loads(source.readline())
		print(json.dumps(storage.manage(action, value, apply)))
		return
	session = Session(source, sys.argv[1] if len(sys.argv) > 1 else None)
	while True:
		line = source.readline()
		if not line:
			break
		try:
			session.handle(line)
		except (SystemExit, OSError, ValueError, zlib.error) as error:
			print(json.dumps(['error', str(error)]), flush=True)
			sys.exit(1)
		if not session.persistent:
			break
