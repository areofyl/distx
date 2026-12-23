"""Language-independent selection of regular files produced by a build."""
import json
import os
from pathlib import Path
import stat
import tempfile

def eligible(name):
	path = Path(name)
	if (not path.name or path.is_absolute() or str(path) != name or not name.isprintable()
			or any(part.startswith('.') for part in path.parts)):
		return False
	return True

def product(root, name, info, tools):
	# Read only a short header. In particular, ELF relocatable objects are
	# intermediate even if the toolchain sets the execute bit on them.
	if not info[2] or not eligible(name) or (tools and tools.intermediate(Path(name))):
		return False
	path = root / name
	try:
		with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as f:
			if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
				return False
			header = f.read(18)
	except OSError:
		return False
	if header.startswith(b'\x7fELF'):
		return header[16:18] in (b'\x02\0', b'\x03\0', b'\0\x02', b'\0\x03')
	if info[3] & 0o111 or header.startswith((b'MZ', b'\0asm', b'\xcf\xfa\xed\xfe', b'\xfe\xed\xfa\xcf')):
		return True
	return tools is not None and tools.product_hint(Path(name))

def select_products(root, before, after, inputs, previous, tools=None):
	products = {}
	for name, info in after.items():
		if name in inputs:
			continue
		if before.get(name) == info:
			# A no-op rebuild can still restore an output deleted on the client.
			if previous.get(name) == list(info):
				products[name] = previous[name]
		elif product(root, name, info, tools):
			products[name] = list(info)
	return products

def load_outputs(path):
	try:
		return json.loads(path.read_bytes())
	except FileNotFoundError:
		return {}

def save_outputs(path, outputs):
	path.parent.mkdir(mode=0o700, exist_ok=True)
	tmp = tempfile.NamedTemporaryFile(dir=path.parent, mode='w', delete=False)
	try:
		with tmp:
			json.dump(outputs, tmp)
		os.replace(tmp.name, path)
	finally:
		Path(tmp.name).unlink(missing_ok=True)
