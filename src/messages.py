"""Shared workspace handshake. Named fields serialize as compact JSON arrays."""
from collections import namedtuple

MODES = ('explicit', 'reuse', 'report', 'auto')

Request = namedtuple('Request', 'key files command requested parser compress version local_outputs '
	'profile mode kib generic product_inputs')
Reply = namedtuple('Reply', 'uploads removed candidates compress reused')

def invalid_links(files):
	"""Check literal link text against the manifest, never against the host filesystem."""
	links = [(name, value) for name, value in files.items() if isinstance(value, str)]
	if not links:
		return
	dirs = {''}
	for name in files:
		parent = name.rpartition('/')[0]
		while parent not in dirs:
			dirs.add(parent)
			parent = parent.rpartition('/')[0]
	for name, target in links:
		parent = name.rpartition('/')[0]
		if name in dirs or target.startswith('/') or '\0' in target:
			yield name
			continue
		for part in target.split('/'):
			if parent not in dirs or (part == '..' and not parent):
				break
			if part == '..':
				parent = parent.rpartition('/')[0]
			elif part not in ('', '.'):
				parent = parent + '/' + part if parent else part
		else:
			if parent in files and parent not in dirs and not isinstance(files[parent], str):
				continue
		yield name

def parse_request(fields):
	if not isinstance(fields, list) or len(fields) != len(Request._fields):
		raise ValueError('distx: invalid workspace request')
	request = Request(*fields)
	if request.mode not in MODES:
		raise ValueError('distx: unknown workspace output mode')
	return request

def parse_reply(fields, files):
	if not isinstance(fields, list) or len(fields) != len(Reply._fields):
		raise ValueError('invalid workspace reply')
	reply = Reply(*fields)
	for names in (reply.uploads, reply.candidates):
		if (not isinstance(names, list) or not all(isinstance(name, str) for name in names)
				or len(set(names)) != len(names)):
			raise ValueError('invalid workspace file list')
	if any(name not in files or isinstance(files[name], str) for name in reply.uploads):
		raise ValueError('worker requested an input outside the manifest')
	if (type(reply.removed) is not int or reply.removed < 0 or type(reply.reused) is not int
			or not 0 <= reply.reused <= len(files) - len(reply.uploads)):
		raise ValueError('invalid workspace file counts')
	return reply
