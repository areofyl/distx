"""Check the workspace handshake independently of SSH."""
import json
import unittest

from src.messages import MODES, Reply, Request, parse_reply, parse_request

class WorkspaceMessages(unittest.TestCase):
	def test_request(self):
		for mode in MODES:
			request = Request(command=['tool', '', 'a\nb'], requested=['out'], key='k',
				mode=mode, profile=True, kib=123, files=None, compress='zlib',
				version='v', generic=True, local_outputs={}, parser=None, product_inputs=None)
			decoded = parse_request(json.loads(json.dumps(request)))
			self.assertEqual(decoded, request)
			self.assertEqual(decoded.local_outputs, {})
			self.assertIsNone(decoded.files)
		with self.assertRaisesRegex(ValueError, 'output mode'):
			parse_request(list(request._replace(mode='unknown')))

	def test_reply(self):
		reply = Reply(removed=2, reused=1, uploads=['input'], compress=None, candidates=['out'])
		files = {'input': None, 'cached': None}
		self.assertEqual(parse_reply(json.loads(json.dumps(reply)), files), reply)
		for invalid in (reply._replace(uploads=['other']), reply._replace(uploads=['input', 'input']),
				reply._replace(reused=2), reply._replace(removed=-1), reply._replace(candidates='out')):
			with self.assertRaises(ValueError):
				parse_reply(list(invalid), files)

	def test_mismatched_headers(self):
		for parse in (parse_request, lambda fields: parse_reply(fields, {})):
			for fields in ({}, None, [], ['manifest'], [None] * 14):
				with self.assertRaises(ValueError):
					parse(fields)
