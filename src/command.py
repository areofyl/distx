"""Run one workspace command and track its explicit or discovered products."""
import hashlib
import json
import os
import select
import signal
import socket
import subprocess
import sys
import tempfile
from time import perf_counter

from .changes import report, snapshot
from .hooks import adapters
from .products import load_outputs, save_outputs, select_products
from .transfer import BLOCK, SIZE, read_exact
from .tree import stamp

def product_key(command, tools):
	identity = tools.product_identity(command) if tools else [None, command]
	return hashlib.sha256(json.dumps(identity).encode()).hexdigest()

def read_stdin(source, stack):
	# Spool redirected input so a command cannot consume the next request.
	command_input = stack.enter_context(tempfile.TemporaryFile())
	while True:
		n, = SIZE.unpack(read_exact(source, SIZE.size))
		if not n:
			break
		if not 0 < n <= BLOCK:
			sys.exit('distx: invalid input block')
		command_input.write(read_exact(source, n))
	command_input.seek(0)
	return command_input

# Commands returning artifacts use length-prefixed stdout and file records.
def relay(data, kind='stdout'):
	print(json.dumps([kind, len(data)]), flush=True)
	sys.stdout.buffer.write(data)
	sys.stdout.buffer.flush()

def relay_command(child, parent, root, parse, artifacts):
	streams = {child.stdout.fileno(): child.stdout, child.stderr.fileno(): child.stderr}
	events = select.poll()
	for fd in streams:
		events.register(fd, select.POLLIN)
	events.register(parent, select.POLLIN)
	# A closed SSH output pipe also cancels a quiet command. Stdin EOF is
	# normal for builds without redirected input.
	events.register(sys.stdout, 0)
	partial = b''
	while streams:
		for fd, _ in events.poll():
			if fd not in streams:
				raise BrokenPipeError('workspace connection closed')
			stream = streams[fd]
			data = stream.read1(65536)
			if not data:
				events.unregister(fd)
				del streams[fd]
			elif parse and stream is child.stdout:
				lines = (partial + data).split(b'\n')
				partial = lines.pop()
				for row in lines:
					parse(row + b'\n', root, artifacts, relay)
			else:
				relay(data, 'stdout' if stream is child.stdout else 'stderr')
	if partial:
		parse(partial, root, artifacts, relay)
	# Commands can close both descriptors long before exiting.
	while True:
		try:
			return child.wait(timeout=0.1)
		except subprocess.TimeoutExpired:
			if events.poll(0):
				raise BrokenPipeError('workspace connection closed')

def execute(command, root, command_input, parse, artifacts, profile, parent):
	if profile:
		start = perf_counter()
	with subprocess.Popen(command, cwd=root, stdin=command_input, stdout=subprocess.PIPE,
			stderr=subprocess.PIPE, start_new_session=True) as child:
		try:
			status = relay_command(child, parent, root, parse, artifacts)
		finally:
			# Kill only this job's process group, before reaping its leader.
			if child.returncode is None:
				try:
					os.killpg(child.pid, signal.SIGKILL)
				except ProcessLookupError:
					pass
		if profile:
			print(json.dumps(['command', perf_counter() - start]), flush=True)
		return status if status >= 0 else 128 - status

class Build:
	def __init__(self, tree, request):
		self.tree = tree
		self.request = request
		self.tools = None if request.generic else adapters
		self.artifacts = set(request.requested)
		self.candidates = request.requested
		self.parse = None
		if request.parser:
			if not self.tools or request.parser not in self.tools.PARSERS:
				sys.exit('distx: unsupported output parser')
			self.parse = self.tools.PARSERS[request.parser]
			self.hints = tree.project / (request.parser + '-outputs.json')
			self.candidates = load_outputs(self.hints) or []
		self.automatic = request.mode == 'auto' and not self.parse
		self.report_only = request.mode == 'report'
		self.selected = {}
		self.history = None
		if (self.automatic or self.report_only) and request.product_inputs is not None:
			key = product_key(request.command, self.tools)
			self.history = tree.project / 'products-v2' / key
			record = load_outputs(self.history)
			# Older local copies can still supply delta bytes after an edit.
			# Only a matching input manifest can restore an unchanged product.
			previous = record.get('products', {})
			if self.automatic:
				self.candidates = sorted(previous)
			if record.get('inputs') == request.product_inputs:
				self.selected = previous

	def supervise(self, command_input, parent):
		# This process retains the workspace lock if the receiver is killed.
		# Stop the job and quarantine partial targets before a retry can start.
		request = self.request
		original = {name: stamp(self.tree.destination(name)) for name in request.requested}
		status = 1
		try:
			status = execute(request.command, self.tree.root, command_input, self.parse,
				self.artifacts, request.profile, parent)
		except OSError as error:
			status = 127 if isinstance(error, FileNotFoundError) else 126
			relay((f'distx: {error}\n').encode(), 'stderr')
		finally:
			if status:
				self.tree.quarantine(original)
		parent.sendall(json.dumps([status, sorted(self.artifacts)]).encode())

	def run_supervised(self, command_input):
		# Only the result crosses this socket. EOF in the opposite direction
		# signals receiver death even when the command writes nothing.
		supervisor, parent = socket.socketpair()
		with supervisor, parent:
			pid = os.fork()
			if not pid:
				try:
					supervisor.close()
					os.setsid()
					self.supervise(command_input, parent)
					os._exit(0)
				except (SystemExit, Exception) as error:
					print(f'distx: build supervisor: {error}', file=sys.stderr, flush=True)
				finally:
					os._exit(1)
			parent.close()
			try:
				with supervisor.makefile('rb') as reply:
					data = reply.read()
			finally:
				supervisor.close()
				_, result = os.waitpid(pid, 0)
		if result:
			sys.exit('distx: build supervisor failed')
		return json.loads(data)

	def run(self, command_input, files):
		if self.report_only or self.automatic:
			before = snapshot(self.tree.root)
		status, artifacts = self.run_supervised(command_input)
		self.artifacts.update(artifacts)
		if not status and self.parse and artifacts != self.candidates:
			save_outputs(self.hints, artifacts)
		if self.report_only or self.automatic:
			self.discover(files, before, status)
		return status

	def discover(self, files, before, status):
		# Include partial changes in the diagnostic stream on failure.
		root = self.tree.root
		after = snapshot(root)
		if self.report_only or status:
			relay(report(before, after), 'stderr')
		if status:
			return
		products = select_products(root, before, after, files, self.selected, self.tools)
		if self.history is not None and products != self.selected:
			save_outputs(self.history, {'inputs': self.request.product_inputs, 'products': products})
		if self.automatic:
			self.artifacts.update(products)
			if not self.artifacts:
				relay(b'[distx] No build products detected. Use --output to select a file.\n', 'stderr')
