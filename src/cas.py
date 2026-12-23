"""Verified input blobs private to a locked worker workspace."""
import errno
import hashlib
import os
import re
import shutil
import stat
import sys

from .storage import private_dir
from .transfer import BLOCK, read_exact, receive_blocks

ADDRESS = re.compile(r'(?:b3-)?[0-9a-f]{64}')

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
		with target.open('wb') as dst:
			while size:
				data = src.read(min(size, BLOCK))
				if not data:
					return False
				digest.update(data)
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
	def __init__(self, project, staging, files, changed):
		self.root = project / 'objects'
		if changed:
			private_dir(self.root)
		self.staging = staging
		self.files = files
		self.uploads = []
		self.copies = {}
		self.targets = {}
		first = {}
		for index, name in enumerate(changed):
			self.targets[name] = staging / str(index)
			address, _, size = files[name]
			if not ADDRESS.fullmatch(address) or type(size) is not int or size < 0:
				sys.exit('distx: invalid input address or size')
			if address in first:
				origin = first[address]
				if files[origin][2] != size:
					sys.exit('distx: inconsistent input size')
				self.copies[name] = origin
				continue
			first[address] = name
			if not restore(self.root / address, self.targets[name], address, size):
				self.uploads.append(name)

	def receive(self, source, codec, inline):
		for name in self.uploads:
			address, _, size = self.files[name]
			blob = self.staging / address
			with blob.open('xb') as dst, self.targets[name].open('wb') as target:
				writer = Incoming(dst, target)
				receive_blocks(source, writer, size, codec=codec)
				if not writer.finish(address, source):
					sys.exit('distx: input checksum mismatch: ' + name)
		if (self.uploads or not inline) and source.read(1) != b'!':
			sys.exit('distx: incomplete workspace transfer')
		for name in self.uploads:
			address = self.files[name][0]
			os.replace(self.staging / address, self.root / address)
		# A command can rewrite any input. Never hard-link it to an object or sibling.
		for name, origin in self.copies.items():
			shutil.copyfile(self.targets[origin], self.targets[name])

	def trim(self, old):
		# Keep the current and preceding manifests for short edit/revert cycles.
		keep = {info[0] for info in self.files.values()}
		keep.update(info[0] for info, _ in old.values())
		for address in os.listdir(private_dir(self.root)):
			if address not in keep and ADDRESS.fullmatch(address):
				(self.root / address).unlink(missing_ok=True)
