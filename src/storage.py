"""Inspect and reclaim inactive worker trees. All removal is opt-in."""
from collections import Counter
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import stat
import sys
import tempfile
from time import strftime, localtime

from .products import load_outputs, save_outputs

ADDRESS = re.compile(r'(?:b3-)?[0-9a-f]{64}')

def private_dir(path):
	path.mkdir(mode=0o700, exist_ok=True)
	st = path.lstat()
	if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.geteuid() or st.st_mode & 0o077:
		sys.exit("distx: unsafe workspace directory " + str(path))
	return path

def check_key(key):
	if not re.fullmatch('[0-9a-f]{64}', key):
		sys.exit('distx: expected a full workspace ID')

def workspaces():
	return private_dir(private_dir(Path.home() / '.distx') / 'workspaces')

def remember_origin(key):
	# The client can identify its own projects without disclosing the
	# original hostname or absolute source path to the worker.
	base = Path.home() / '.distx'
	base.mkdir(mode=0o700, exist_ok=True)
	path = base / 'origins' / key
	if not path.exists():
		save_outputs(path, os.getcwd())

@contextmanager
def workspace_lock(project, create=False):
	flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
	fd = os.open(project / 'lock', flags | (os.O_CREAT if create else 0), 0o600)
	try:
		if not stat.S_ISREG(os.fstat(fd).st_mode):
			sys.exit('distx: invalid workspace lock')
		try:
			fcntl.flock(fd, fcntl.LOCK_EX | (0 if create else fcntl.LOCK_NB))
		except BlockingIOError:
			yield False
			return
		# A cleanup could have won the lock while this build was waiting.
		if not os.path.samestat(os.fstat(fd), (project / 'lock').lstat()):
			sys.exit('distx: workspace replaced, retry the build')
		if create:
			os.utime(fd)
		yield True
	finally:
		os.close(fd)

class ObjectStore:
	"""Keep each directory small, even while staging a large checkout."""
	def __init__(self, root):
		self.root = root
		self.dirs = {}

	def path(self, address):
		# Both SHA-256 and b3- addresses end in 64 hexadecimal digits.
		prefix = address[-64:-62]
		if prefix not in self.dirs:
			self.dirs[prefix] = private_dir(self.root / prefix)
		return self.dirs[prefix] / address

	def entries(self):
		# Include legacy flat pins until their workspace next changes.
		for name in os.listdir(self.root):
			if ADDRESS.fullmatch(name):
				yield self.root / name
			elif re.fullmatch('[0-9a-f]{2}', name):
				shard = private_dir(self.root / name)
				for address in os.listdir(shard):
					if ADDRESS.fullmatch(address) and address[-64:-62] == name:
						yield shard / address

	def migrate(self):
		for address in os.listdir(self.root):
			if ADDRESS.fullmatch(address):
				old = self.root / address
				target = self.path(address)
				if stat.S_ISREG(old.lstat().st_mode):
					try:
						os.link(old, target, follow_symlinks=False)
					except FileExistsError:
						pass
					old.unlink()

def index_existing(root, pool):
	# Older workers kept only per-project objects. Index them once without
	# opening build trees. Every hit still goes through content verification.
	for _, project in candidates(root):
		objects = project / 'objects'
		try:
			info = objects.lstat()
			if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
				continue
			for entry in ObjectStore(objects).entries():
				if stat.S_ISREG(entry.lstat().st_mode):
					try:
						os.link(entry, pool.path(entry.name), follow_symlinks=False)
					except (FileExistsError, FileNotFoundError):
						pass
		except FileNotFoundError:
			continue

@contextmanager
def object_pool(root):
	# Serialize only index changes. Never wait for a workspace lock, a
	# transfer or a build while holding this lock.
	pool = private_dir(root / 'objects')
	fd = os.open(pool / '.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
	try:
		if not stat.S_ISREG(os.fstat(fd).st_mode):
			sys.exit('distx: invalid object lock')
		fcntl.flock(fd, fcntl.LOCK_EX)
		# Mark completion only after the pass so interruption is retryable.
		store = ObjectStore(pool)
		version = os.read(fd, 1)
		if version != b'2':
			store.migrate()
			if not version:
				index_existing(root, store)
			os.lseek(fd, 0, os.SEEK_SET)
			os.write(fd, b'2')
		yield store
	finally:
		os.close(fd)

def collect_objects(root, addresses=None):
	# Each workspace owns a hard link. The index alone keeps no data alive.
	if not (root / 'objects').exists():
		return
	with object_pool(root) as pool:
		paths = pool.entries() if addresses is None else (
			pool.path(address) for address in addresses if ADDRESS.fullmatch(address))
		for path in paths:
			try:
				if path.lstat().st_nlink == 1:
					path.unlink()
			except FileNotFoundError:
				pass

def usage(project, links=None):
	total = 0
	if links is None:
		links = {}
	def failed(error):
		raise error
	for _, dirs, files, fd in os.fwalk(project, onerror=failed, follow_symlinks=False):
		total += os.fstat(fd).st_blocks * 512
		for name in files:
			try:
				info = os.stat(name, dir_fd=fd, follow_symlinks=False)
				if info.st_nlink > 1:
					key = (info.st_dev, info.st_ino)
					if key in links:
						continue
					links[key] = info.st_blocks * 512
				total += info.st_blocks * 512
			except FileNotFoundError:
				continue
	return total

def candidates(root):
	for project in root.iterdir():
		if not re.fullmatch('[0-9a-f]{64}', project.name):
			continue
		try:
			info = project.lstat()
			if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
				continue
			lock = (project / 'lock').lstat()
			if not stat.S_ISREG(lock.st_mode) or not stat.S_ISDIR((project / 'tree').lstat().st_mode):
				continue
			yield lock.st_mtime_ns, project
		except FileNotFoundError:
			continue

def budget(root):
	try:
		value = json.loads((root / 'limit.json').read_bytes())
	except FileNotFoundError:
		return None
	if type(value) is not int or value <= 0:
		raise ValueError('invalid workspace budget')
	return value

def enforce(project, relay):
	# A budget is a soft ceiling. Never sacrifice the current build, an
	# active workspace or a command's exit status to meet it.
	try:
		limit = budget(project.parent)
		if limit is None:
			return
		_, total, _ = manage('prune', limit, True, keep=project.name)
		if total > limit * 1024**2:
			relay(b'[distx] Active workspaces exceed the cache budget.\n', 'stderr')
	except (OSError, ValueError, SystemExit) as error:
		relay(f'[distx] Cache cleanup skipped: {error}\n'.encode(), 'stderr')

def manage(action, value, apply, keep=None):
	root = workspaces()
	if action == 'limit':
		if value is not None and (type(value) is not int or value <= 0):
			sys.exit('distx: expected a positive MiB limit or off')
		if apply:
			if value is None:
				(root / 'limit.json').unlink(missing_ok=True)
			else:
				save_outputs(root / 'limit.json', value)
		action = 'list' if value is None else 'prune'
	if action == 'remove':
		check_key(value)
	elif action == 'prune':
		if type(value) is not int or value < 0:
			sys.exit('distx: invalid cache limit')
	elif action != 'list':
		sys.exit('distx: unknown workspace action')
	rows = []
	owners = Counter()
	linked = {}
	total = 0
	for used, project in sorted(candidates(root)):
		if action == 'remove' and project.name != value:
			continue
		try:
			links = {}
			size = usage(project, links)
		except FileNotFoundError:
			continue
		rows.append([project.name, size, used, 'keep'])
		linked[project.name] = links
		total += size - sum(n for inode, n in links.items() if owners[inode])
		owners.update(links.keys())
	if action == 'remove' and not rows:
		sys.exit('distx: workspace not found')
	for row in rows:
		key, size, used, _ = row
		if key == keep:
			continue
		project = root / key
		try:
			with workspace_lock(project) as idle:
				if not idle or (project / 'lock').lstat().st_mtime_ns != used:
					row[3] = 'busy'
					continue
				if action == 'list' or (action == 'prune' and total <= value * 1024**2):
					continue
				if apply:
					# Detach the tree before releasing the lock or deleting any files.
					if not shutil.rmtree.avoids_symlink_attacks:
						sys.exit('distx: safe workspace removal unavailable')
					with tempfile.TemporaryDirectory(dir=root) as trash:
						os.rename(project, Path(trash) / 'old')
				row[3] = 'removed' if apply else 'would-remove'
				# A busy or retained workspace can still own the same blocks.
				owners.subtract(linked[key].keys())
				total -= size - sum(n for inode, n in linked[key].items() if owners[inode])
		except FileNotFoundError:
			row[3] = 'changed'
	if apply and action in ('remove', 'prune') and any(row[3] == 'removed' for row in rows):
		collect_objects(root)
	return rows, total, budget(root)

def command(args, invoke):
	apply = args[-1:] == ['--apply']
	if apply:
		args = args[:-1]
	if len(args) < 2:
		sys.exit('distx: expected workspace action and host')
	action, host, *options = args
	value = None
	if not host or host.startswith('-'):
		sys.exit('distx: invalid workspace host')
	if action == 'remove' and len(options) == 1:
		value = options[0]
		check_key(value)
	elif action == 'prune' and len(options) == 2 and options[0] == '--max-mib' and options[1].isdecimal():
		value = int(options[1])
	elif action == 'limit' and len(options) == 1:
		if options[0] != 'off':
			if not options[0].isdecimal() or int(options[0]) <= 0:
				sys.exit('distx: expected a positive MiB limit or off')
			value = int(options[0])
	elif action != 'list' or options or apply:
		sys.exit('distx: invalid workspace arguments. See distx --help')
	request = [action, value, apply]
	rows, total, limit = manage(*request) if host == 'localhost' else invoke(host, request)
	print('ID\tBYTES\tLAST USE\tACTION\tLOCAL PROJECT')
	for key, size, used, state in rows:
		check_key(key)
		origin = load_outputs(Path.home() / '.distx' / 'origins' / key)
		date = strftime('%Y-%m-%d %H:%M', localtime(used / 1e9))
		print(key, size, date, state, json.dumps(origin) if origin else '(unknown)', sep='\t')
	if action == 'limit' and not apply:
		print('Preview only. Append --apply to change the ongoing budget and apply cleanup.')
	elif action != 'list' and not apply:
		print('Preview only. Append --apply to remove the selected workspaces.')
	if action != 'remove':
		print(f'{total} bytes remaining')
		print('Automatic cleanup off' if limit is None else f'Automatic cleanup enabled at {limit} MiB')
	return int((action == 'remove' and rows[0][3] in ('busy', 'changed')) or
		(action == 'prune' and total > value * 1024**2))
