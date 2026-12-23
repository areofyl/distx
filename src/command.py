"""Run one workspace command and track its explicit or discovered products."""
import hashlib
import json
import selectors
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

def execute(command, root, command_input, parse, artifacts, profile):
	if profile:
		start = perf_counter()
	with subprocess.Popen(command, cwd=root, stdin=command_input, stdout=subprocess.PIPE,
			stderr=subprocess.PIPE) as child, selectors.DefaultSelector() as streams:
		streams.register(child.stdout, selectors.EVENT_READ, 'stdout')
		streams.register(child.stderr, selectors.EVENT_READ, 'stderr')
		partial = b''
		while streams.get_map():
			for key, _ in streams.select():
				data = key.fileobj.read1(65536)
				if not data:
					streams.unregister(key.fileobj)
				elif parse and key.data == 'stdout':
					lines = (partial + data).split(b'\n')
					partial = lines.pop()
					for row in lines:
						parse(row + b'\n', root, artifacts, relay)
				else:
					relay(data, key.data)
		if partial:
			parse(partial, root, artifacts, relay)
		status = child.wait()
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

	def run(self, command_input, files):
		request = self.request
		root = self.tree.root
		original = {name: stamp(self.tree.destination(name)) for name in request.requested}
		if self.report_only or self.automatic:
			before = snapshot(root)
		try:
			status = execute(request.command, root, command_input, self.parse, self.artifacts, request.profile)
			if not status and self.parse and sorted(self.artifacts) != self.candidates:
				save_outputs(self.hints, sorted(self.artifacts))
		except OSError as e:
			relay((f'distx: {e}\n').encode(), 'stderr')
			status = 127 if isinstance(e, FileNotFoundError) else 126
		if status:
			self.tree.quarantine(original)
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
