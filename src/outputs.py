"""Prepare verified delta bases and stream worker outputs to the client."""
from collections import Counter
import json
import os
import sys
from time import perf_counter, sleep

from .transfer import BLOCK, CACHE_SLOTS, PATCH_BUDGET, fingerprint, send_blocks, verified_basis
from .tree import stamp

class PacedWriter:
	"""Space artifact writes without banking unused bandwidth during a stall."""
	def __init__(self, stream, kib):
		self.stream = stream
		self.rate = kib * 1024
		# Aim for a write every 5 ms, keeping bursts between 1 and 64 KiB.
		self.step = min(BLOCK, max(1024, self.rate // 200))
		self.deadline = 0

	def write(self, data):
		data = memoryview(data)
		for start in range(0, len(data), self.step):
			chunk = data[start:start + self.step]
			now = perf_counter()
			if self.deadline > now:
				sleep(self.deadline - now)
			elif now - self.deadline > 0.030:
				# Tolerate coarse sleep timers, but discard credit after stalls.
				self.deadline = now
			self.stream.write(chunk)
			self.flush()
			self.deadline += len(chunk) / self.rate

	def flush(self):
		self.stream.flush()

def remember_signatures(signature_cache, outputs):
	# Resolve all references against the snapshot advertised by the last
	# response before admitting new entries that could evict them.
	previous = set(signature_cache)
	for local in outputs.values():
		if local[3] is None:
			# A missing reference still permits a verified literal transfer.
			local[3] = signature_cache.get(local[2], [])
	for local in outputs.values():
		digest, chunks = local[2:]
		if chunks:
			signature_cache.pop(digest, None)
			signature_cache[digest] = chunks
			if len(signature_cache) > CACHE_SLOTS:
				del signature_cache[next(iter(signature_cache))]
	if previous != signature_cache.keys():
		return list(signature_cache)

def matches_result(tree, name, expected, local):
	path = tree.destination(name)
	info = stamp(path)
	if not info or info != expected or local[:2] != [info[1], bool(info[4] & 0o111)]:
		return False
	with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as f:
		return fingerprint(f) == local[2] and stamp(path) == info

def snapshot_bases(tree, local_outputs, timings):
	# The build may truncate the old output in place. Keep verified bytes
	# only for this request, with one shared limit across all outputs.
	previous = {}
	if timings is not None:
		start = perf_counter()
	remaining = PATCH_BUDGET
	for name, local in local_outputs.items():
		if not 128 <= local[0] <= remaining:
			continue
		try:
			path = tree.destination(name)
			info = stamp(path)
			if not info or info[1] != local[0]:
				continue
			fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
			with os.fdopen(fd, 'rb') as f:
				data = verified_basis(f, local)
		except OSError:
			continue
		if data is not None:
			previous[name] = data
			remaining -= len(data)
	if timings is not None:
		timings['snapshot'] = perf_counter() - start
	return previous

def send_outputs(tree, artifacts, local_outputs, previous, compress, kib, timings):
	dest = PacedWriter(sys.stdout.buffer, kib) if kib else sys.stdout.buffer
	# Prefer local delta bases so a missing sibling can reuse an unchanged file.
	outputs = {}
	sizes = Counter()
	for name in sorted(artifacts, key=lambda n: (n not in local_outputs, n)):
		path = tree.destination(name)
		info = stamp(path)
		if not info:
			sys.exit('distx: missing or unsafe output: ' + name)
		outputs[name] = (path, info)
		sizes[info[1]] += 1

	origins = {}
	links = {}
	for name, (path, info) in outputs.items():
		with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), 'rb') as f:
			size = info[1]
			executable = bool(info[4] & 0o111)
			local = local_outputs.get(name)
			comparable = local and local[:2] == [size, executable]
			if comparable or sizes[size] > 1:
				if timings is not None:
					start = perf_counter()
				identity = (os.fstat(f.fileno()).st_dev, *info)
				if identity not in links:
					links[identity] = fingerprint(f)
					f.seek(0)
				digest = links[identity]
				if stamp(path) != info:
					sys.exit('distx: output changed during transfer: ' + name)
				if timings is not None:
					timings['check'] += perf_counter() - start
				origin = origins.setdefault((size, digest), name)
				if comparable and digest == local[2]:
					print(json.dumps(['unchanged', name]), flush=True)
					continue
				if origin != name:
					print(json.dumps(['copy', name, size, executable, origin, digest]), flush=True)
					continue
			print(json.dumps(['file', name, size, executable]), flush=True)
			send_blocks(f, dest, size, compress, local, verify=True, timings=timings,
				previous=previous.get(name), flush_interval=8192)
		if stamp(path) != info:
			sys.exit('distx: output changed during transfer: ' + name)
	return outputs
