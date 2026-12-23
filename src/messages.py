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

def parse_reply(fields):
	if not isinstance(fields, list) or len(fields) != len(Reply._fields):
		raise ValueError('invalid workspace reply')
	return Reply(*fields)
