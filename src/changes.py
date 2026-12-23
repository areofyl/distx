"""Compare regular files around a command without reading their contents."""
import json
import os
import stat
import subprocess
import sys

def snapshot(root):
	def failed(error):
		raise error

	files = {}
	for folder, _, names, fd in os.fwalk(root, onerror=failed, follow_symlinks=False):
		prefix = os.path.relpath(folder, root)
		for name in names:
			try:
				info = os.stat(name, dir_fd=fd, follow_symlinks=False)
			except FileNotFoundError:
				continue
			if stat.S_ISREG(info.st_mode):
				path = name if prefix == '.' else os.path.join(prefix, name)
				files[path] = (info.st_dev, info.st_ino, info.st_size, info.st_mode,
					info.st_mtime_ns, info.st_ctime_ns)
	return files

def report(before, after):
	# Sort only changed paths, even when the workspace has a large cache.
	changed = {path: 'Removed' for path in before.keys() - after.keys()}
	for path, current in after.items():
		if path not in before:
			changed[path] = 'Created'
		elif before[path] != current:
			changed[path] = 'Modified'
	lines = []
	for path, action in sorted(changed.items()):
		# A filename must not be able to add another line to the report.
		name = path if path.isprintable() else json.dumps(path)
		lines.append(f'[distx] {action} {name}\n')
	return ''.join(lines).encode() if lines else b'[distx] No file changes\n'

def local_build(command):
	before = snapshot('.')
	try:
		status = subprocess.run(command).returncode
	except OSError as error:
		print(f'distx: {error}', file=sys.stderr)
		return 127 if isinstance(error, FileNotFoundError) else 126
	sys.stderr.buffer.write(report(before, snapshot('.')))
	return status if status >= 0 else 128 - status
