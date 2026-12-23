"""Language-independent selection of regular files produced by a build."""
import json
import os
from pathlib import Path
import tempfile

def eligible(name):
	path = Path(name)
	if (not path.name or path.is_absolute() or str(path) != name or not name.isprintable()
			or any(part.startswith('.') for part in path.parts)):
		return False
	return True

def select_products(root, before, after, inputs, previous, tools=None):
	products = {}
	for name, info in after.items():
		if name in inputs or not info[2]:
			continue
		# Generic builds use only the regular-file snapshot, even on a history hit.
		if tools is None and not (info[3] & 0o111):
			continue
		if before.get(name) == info:
			# A no-op rebuild can still restore an output deleted on the client.
			if previous.get(name) == list(info):
				products[name] = previous[name]
		elif eligible(name) and (tools is None or tools.product(root, Path(name), info[3])):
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
