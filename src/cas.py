"""Verified input blobs shared across a worker account, pinned by workspace."""
from contextlib import nullcontext
import errno
import hashlib
import os
import shutil
import stat
import sys
from time import perf_counter

from .storage import ADDRESS, ObjectStore, collect_objects, object_pool, private_dir
from .transfer import BLOCK, read_exact, receive_blocks

# The worker may have no BLAKE3 library. In that case the client also sends
# a streaming SHA-256 checksum. Bind it to the BLAKE3 address in the stored
# trailer so swapping two objects cannot produce a false hit.
def tag(address, digest):
	return hashlib.sha256(address.encode() + digest.digest()).digest()

def restore(blob, target, address, size):
	blake = address.startswith('b3-')
	try:
		fd = os.open(blob, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
	except OSError as error:
		if error.errno in (errno.ENOENT, errno.ELOOP, errno.EACCES):
			return False
		raise
	with os.fdopen(fd, 'rb') as src:
		info = os.fstat(fd)
		if not stat.S_ISREG(info.st_mode) or info.st_size != size + (32 if blake else 0):
			return False
		digest = hashlib.sha256()
		with (target.open('wb') if target else nullcontext()) as dst:
			while size:
				data = src.read(min(size, BLOCK))
				if not data:
					return False
				digest.update(data)
				if dst:
					dst.write(data)
				size -= len(data)
		return src.read(32) == tag(address, digest) if blake else digest.hexdigest() == address

class Incoming:
	"""Verify and stage both copies in one pass through the decoded stream."""
	def __init__(self, blob, target):
		self.blob = blob
		self.target = target
		self.digest = hashlib.sha256()

	def write(self, data):
		self.digest.update(data)
		self.blob.write(data)
		self.target.write(data)

	def finish(self, address, source):
		if not address.startswith('b3-'):
			return self.digest.hexdigest() == address
		if read_exact(source, 32) != self.digest.digest():
			return False
		self.blob.write(tag(address, self.digest))
		return True

class Inputs:
	def __init__(self, project, staging, files, changed, fresh=None):
		self.workspaces = project.parent
		self.pins = ObjectStore(project / 'objects')
		# On first use, cache hits and uploads can share a single staged
		# pin directory. Never replace an existing workspace's pin set.
		self.new_pins = fresh is not None and not os.path.lexists(self.pins.root)
		if self.new_pins:
			self.blobs = ObjectStore(private_dir(staging / 'objects'))
		else:
			self.blobs = ObjectStore(staging)
		if changed and not self.new_pins:
			private_dir(self.pins.root)
			self.pins.migrate()
		self.staging = staging
		self.fresh = fresh
		self.files = files
		self.uploads = []
		self.copies = {}
		self.targets = {}
		first = {}
		for index, name in enumerate(changed):
			if isinstance(files[name], str):
				staged = staging / ('link-' + str(index))
				staged.symlink_to(files[name])
				self.targets[name] = staged
				continue
			address, _, size = files[name]
			if not ADDRESS.fullmatch(address) or type(size) is not int or size < 0:
				sys.exit('distx: invalid input address or size')
			self.targets[name] = fresh / name if fresh else self.blobs.path(address).with_name(str(index))
			if address in first:
				origin = first[address]
				if files[origin][2] != size:
					sys.exit('distx: inconsistent input size')
				self.copies[name] = origin
				continue
			first[address] = name
		pins = self.blobs if self.new_pins else self.pins
		if first:
			# Pin the inode before verification. Removing a different checkout
			# cannot invalidate our copy, even while this command is running.
			with object_pool(self.workspaces) as pool:
				for address in first:
					try:
						os.link(pool.path(address), pins.path(address), follow_symlinks=False)
					except (FileExistsError, FileNotFoundError):
						pass
		for address, name in first.items():
			pin = pins.path(address)
			if not restore(pin, self.targets[name], address, files[name][2]):
				if self.new_pins:
					# Discard a corrupt hit before creating a private upload.
					pin.unlink(missing_ok=True)
				self.uploads.append(name)

	def receive(self, source, codec, inline, timings=None):
		start = perf_counter() if timings is not None else None
		for name in self.uploads:
			address, _, size = self.files[name]
			blob = self.blobs.path(address)
			with blob.open('xb') as dst, self.targets[name].open('wb') as target:
				writer = Incoming(dst, target)
				receive_blocks(source, writer, size, codec=codec)
				if not writer.finish(address, source):
					sys.exit('distx: input checksum mismatch: ' + name)
		if (self.uploads or not inline) and source.read(1) != b'!':
			sys.exit('distx: incomplete workspace transfer')
		if timings is not None:
			timings['receive'] = perf_counter() - start
			start = perf_counter()
		if self.uploads:
			self.publish()
		if self.new_pins:
			os.replace(self.blobs.root, self.pins.root)
		if timings is not None:
			timings['publish'] = perf_counter() - start
		# A command can rewrite any input. Never hard-link it to an object or sibling.
		for name, origin in self.copies.items():
			shutil.copyfile(self.targets[origin], self.targets[name])

	def publish(self):
		# Never replace a valid object published during the transfer. Pin
		# collisions temporarily so hashing can run outside the pool lock.
		conflicts = {}
		with object_pool(self.workspaces) as pool:
			for name in self.uploads:
				address, _, size = self.files[name]
				blob = self.blobs.path(address)
				try:
					os.link(blob, pool.path(address))
				except FileExistsError:
					candidate = self.staging / ('existing-' + address)
					os.link(pool.path(address), candidate, follow_symlinks=False)
					conflicts[address] = candidate, size
				else:
					if not self.new_pins:
						os.replace(blob, self.pins.path(address))
		for address, (candidate, size) in conflicts.items():
			blob = self.blobs.path(address)
			if restore(candidate, None, address, size):
				os.replace(candidate, blob if self.new_pins else self.pins.path(address))
			else:
				# Repair both names atomically without modifying the bad
				# inode in place. Other workspaces verify their own links.
				with object_pool(self.workspaces) as pool:
					os.replace(blob, pool.path(address))
					os.link(pool.path(address), blob)
					if not self.new_pins:
						os.replace(blob, self.pins.path(address))

	def trim(self, old):
		if self.new_pins:
			# The new directory contains only this manifest's objects.
			return
		# Keep the current and preceding manifests for short edit/revert cycles.
		private_dir(self.pins.root)
		keep = {info[0] for info in self.files.values() if not isinstance(info, str)}
		keep.update(info[0] for info, _ in old.values() if not isinstance(info, str))
		expired = []
		for path in self.pins.entries():
			if path.name not in keep:
				path.unlink(missing_ok=True)
				expired.append(path.name)
		if expired:
			collect_objects(self.workspaces, expired)
