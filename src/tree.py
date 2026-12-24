"""Worker workspace paths, input validation and staged installation."""
from collections import namedtuple
from contextlib import ExitStack
import hashlib
import json
import os
import stat
import struct
import sys

from .messages import invalid_links
from .storage import private_dir
from .transfer import native_library

Manifest = namedtuple('Manifest', 'identity files records')

def stamp(path, dir_fd=None):
	try:
		st = os.lstat(path, dir_fd=dir_fd)
	except (FileNotFoundError, NotADirectoryError):
		return None
	if not stat.S_ISREG(st.st_mode):
		return None
	return [st.st_ino, st.st_size, st.st_ctime_ns, st.st_mtime_ns, st.st_mode]

def load_validator():
	check = getattr(native_library(), 'distx_validate_v1', None)
	if check is None:
		return None
	import ctypes
	check.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_size_t, ctypes.c_char_p, ctypes.c_size_t)
	check.restype = ctypes.c_int
	return check

validate_batch = load_validator()
pack_stamp = struct.Struct('=QQqqQ').pack
MAX_BATCH = 256

def path_parts(name):
	parts = name.split('/')
	if any(part in ('', '.', '..') or '\0' in part for part in parts):
		sys.exit("distx: invalid workspace path")
	return parts

def check_batch(fd, batch, needed):
	# Amortize the Python/C boundary over files sharing a directory descriptor.
	if len(batch) >= 16:
		names = os.fsencode('\0'.join(leaf for _, leaf, _ in batch)) + b'\0'
		try:
			records = b''.join(pack_stamp(*info) for _, _, info in batch)
		except (struct.error, TypeError):
			# Some filesystems support timestamps outside the packed range.
			pass
		else:
			if validate_batch(fd, names, len(names), records, len(records)):
				return
	for name, leaf, expected in batch:
		if stamp(leaf, fd) != expected:
			needed.append(name)

class Workspace:
	def __init__(self, project):
		self.project = project
		self.root = private_dir(project / 'tree')
		self.manifest = project / 'manifest.json'

	def destination(self, name, create=False):
		parts = path_parts(name)
		parent = self.root
		for part in parts[:-1]:
			parent /= part
			if create:
				parent.mkdir(exist_ok=True)
			if parent.is_symlink():
				sys.exit("distx: symlink in workspace path " + name)
		return parent / parts[-1]

	def stage_tree(self, directory, files, old):
		# An empty manifest can still have build products in the tree.
		if old or not files or any(self.root.iterdir()):
			return None
		root = directory / 'tree'
		root.mkdir(mode=0o700)
		# Create parents once in a private, empty tree, before any links.
		parents = set()
		for name in files:
			parent = root
			for part in path_parts(name)[:-1]:
				parent /= part
				if parent not in parents:
					parent.mkdir()
					parents.add(parent)
		return root

	def identity(self, digest):
		return self.project.name, digest, stamp(self.manifest)

	def read_manifest(self, files, digest, cached, source):
		# A second session may have replaced this workspace while we were idle.
		if digest is not None and not isinstance(files, dict):
			base = digest if files is None else bytes.fromhex(files[0])
			if cached and cached.identity == self.identity(base):
				if files is None:
					return cached.files, cached.records
				_, changed, deleted = files
				files = cached.files.copy()
				for name in deleted:
					del files[name]
				files.update(changed)
				return files, cached.records
			print(json.dumps(['manifest']), flush=True)
			files = json.loads(source.readline())
		old = json.loads(self.manifest.read_bytes()) if self.manifest.exists() else {}
		return files, old

	def validate(self, files, old):
		for name in invalid_links(files):
			raise ValueError('distx: invalid workspace symlink: ' + name)
		needed = []
		refresh = set()
		batch = []
		# The client walks directories in order. Pin just the current parent for
		# this validation pass, then close it before any uploads or commands.
		parent = None
		with ExitStack() as directory:
			for name, info in files.items():
				record = old.get(name)
				if isinstance(info, str):
					path = self.destination(name)
					if not record or record[0] != info or not path.is_symlink() or os.readlink(path) != info:
						needed.append(name)
						# Timestamp-based builds stat the referent. Reinstall it from
						# the cache so an older target invalidates dependent outputs.
						target = os.path.normpath(os.path.join(os.path.dirname(name), info))
						if target in old:
							refresh.add(target)
					continue
				if not record or info != record[0]:
					# Keep the upload order identical to the manifest traversal.
					if batch:
						check_batch(fd, batch, needed)
						batch.clear()
					needed.append(name)
					continue
				folder, _, leaf = name.rpartition('/')
				if name.startswith('/') or leaf in ('', '.', '..') or '\0' in name:
					sys.exit("distx: invalid workspace path")
				# Limit temporary storage and retries when one entry changes.
				if batch and (folder != parent or len(batch) == MAX_BATCH):
					check_batch(fd, batch, needed)
					batch.clear()
				if folder != parent:
					directory.close()
					parent = None
					path = self.destination(name)
					try:
						fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
					except (FileNotFoundError, NotADirectoryError, PermissionError):
						# A searchable directory need not be readable.
						if stamp(path) != record[1]:
							needed.append(name)
						continue
					directory.callback(os.close, fd)
					parent = folder
				if validate_batch is not None:
					batch.append((name, leaf, record[1]))
				elif stamp(leaf, fd) != record[1]:
					needed.append(name)
			if batch:
				check_batch(fd, batch, needed)
		if refresh:
			refresh.difference_update(needed)
			needed.extend(sorted(refresh))
		removed = old.keys() - files.keys()
		# Check all removals before changing the tree or acknowledging the manifest.
		for name in removed:
			try:
				mode = self.destination(name).lstat().st_mode
			except FileNotFoundError:
				continue
			if not (stat.S_ISREG(mode) or (isinstance(old[name][0], str) and stat.S_ISLNK(mode))):
				sys.exit('distx: input changed type on worker: ' + name)
		return needed, removed

	def install(self, files, old, inputs, removed):
		# Only remove paths owned by the previous manifest. Keep build outputs.
		for name in removed:
			path = self.destination(name)
			path.unlink(missing_ok=True)
			for parent in path.parents:
				if parent == self.root:
					break
				try:
					parent.rmdir()
				except OSError:
					break
		current = {name: old[name] for name in files if name in old}
		for name, staged in inputs.targets.items():
			path = inputs.fresh / name if inputs.fresh else self.destination(name, True)
			if not isinstance(files[name], str):
				os.chmod(staged, 0o700 if files[name][1] else 0o600)
			if staged != path:
				os.replace(staged, path)
			current[name] = [files[name], stamp(path)]
		if inputs.fresh:
			# Renaming the parent leaves the recorded file stamps intact.
			os.replace(inputs.fresh, self.root)
		if inputs.targets or removed:
			saved = inputs.staging / 'manifest'
			saved.write_text(json.dumps(current))
			os.replace(saved, self.manifest)
			inputs.trim(old)
		return current

	def quarantine(self, original):
		# A failed recipe can leave a newer target that a timestamp-based build
		# will accept on retry. Keep its last failed version outside the tree.
		for name, prior in original.items():
			path = self.destination(name)
			current_output = stamp(path)
			if current_output and current_output != prior:
				failed = private_dir(self.project / 'failed')
				os.replace(path, failed / hashlib.sha256(os.fsencode(name)).hexdigest())
