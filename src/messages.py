"""Shared workspace handshake. Named fields serialize as compact JSON arrays."""
from collections import namedtuple

MODES = ('explicit', 'reuse', 'report', 'auto')

Request = namedtuple('Request', 'key files command requested parser compress version local_outputs '
	'profile mode kib generic product_inputs')
Reply = namedtuple('Reply', 'uploads removed candidates compress reused')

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
	if any(name not in files for name in reply.uploads):
		raise ValueError('worker requested an input outside the manifest')
	if (type(reply.removed) is not int or reply.removed < 0 or type(reply.reused) is not int
			or not 0 <= reply.reused <= len(files) - len(reply.uploads)):
		raise ValueError('invalid workspace file counts')
	return reply
