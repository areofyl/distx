"""Client publication and ownership tests with an isolated project and home."""
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from src.artifacts import ArtifactCache, InstalledOutputs, artifact_stamp, publish, receive_outputs
from src.sync import scanned_file

class ManifestCache(unittest.TestCase):
	def test_large_manifest_delta_and_digest_fallback(self):
		cache = ArtifactCache.__new__(ArtifactCache)
		cache.manifest = bytearray(64 + 4 + 512)
		before = b'a' * 64
		after = before[:32] + b'b' * 32
		files = {str(i): ['c' * 64, 0, 123] for i in range(40)}
		payload = json.dumps(files).encode()
		self.assertGreater(len(payload), len(cache.manifest))
		cache.remember_manifest(before, payload)
		files.pop('1')
		files['2'] = ['d' * 64, 1, 1]
		update = cache.manifest_update(after, files, json.dumps(files).encode())
		self.assertEqual(update, [before[32:].hex(), {'2': files['2']}, ['1']])
		cache.remember_manifest(before, os.urandom(2048))
		self.assertIsNone(cache.manifest_update(before, files, payload))
		self.assertIs(cache.manifest_update(after, files, payload), files)

class Publication(unittest.TestCase):
	def setUp(self):
		root = tempfile.TemporaryDirectory()
		self.addCleanup(root.cleanup)
		self.addCleanup(os.chdir, os.getcwd())
		os.chdir(root.name)
		env = patch.dict(os.environ, HOME=root.name)
		env.start()
		self.addCleanup(env.stop)

	def records(self):
		return InstalledOutputs('example', {}, set())

	def test_changed_input_parent(self):
		Path('src/nested').mkdir(parents=True)
		path = Path('src/nested/unit')
		path.write_bytes(b'input')
		stamp = artifact_stamp(path.stat())
		Path('src').rename('moved')
		Path('src').symlink_to('moved')
		with self.assertRaises(OSError):
			with scanned_file(str(path), stamp):
				self.fail('opened an input through a replaced directory')

	def test_overlapping_builds(self):
		first, second = self.records(), self.records()
		for state, name in ((first, 'one'), (second, 'two')):
			Path(name).write_text(name)
			with state.lock():
				state.remember({name: artifact_stamp(os.lstat(name))})
		self.assertEqual(set(self.records().stamps), {'one', 'two'})

	def test_rollback(self):
		Path('old').write_text('original')
		state = self.records()
		with state.lock():
			state.remember({'old': artifact_stamp(os.lstat('old'))})
		state = self.records()
		pending = {'old': 'first', 'new': 'second', 'last': 'third'}
		for tmp in pending.values():
			Path(tmp).write_text('replacement')
		link = os.link
		def full(src, dst, **kwargs):
			if dst == 'last':
				raise OSError(28, 'simulated disk full')
			link(src, dst, **kwargs)
		with state.lock(), patch.object(os, 'link', full), self.assertRaises(OSError):
			publish(pending, state.stamps, state, None)
		self.assertEqual(Path('old').read_text(), 'original')
		self.assertFalse(Path('new').exists())
		self.assertFalse(Path('last').exists())
		self.assertEqual(set(self.records().stamps), {'old'})
		self.assertFalse(list(Path('.').glob('*.old')))

	def test_explicit_batch_rollback(self):
		Path('old').write_text('original')
		stamps = {'old': artifact_stamp(os.lstat('old'))}
		Path('first').write_text('replacement')
		Path('second').write_text('another')
		link = os.link
		def full(src, dst, **kwargs):
			if dst == 'new':
				raise OSError(28, 'simulated disk full')
			link(src, dst, **kwargs)
		state = self.records()
		with state.lock(), patch.object(os, 'link', full), self.assertRaises(OSError):
			publish({'old': 'first', 'new': 'second'}, stamps, state, None)
		self.assertEqual(Path('old').read_text(), 'original')
		self.assertFalse(Path('new').exists())
		self.assertFalse(self.records().stamps)
		self.assertFalse(list(Path('.').glob('*.old')))

	def test_explicit_batch_rejects_other_outputs(self):
		wire = BytesIO(b'["file","unrequested",0,false]\n')
		with self.assertRaisesRegex(SystemExit, 'unexpected output'):
			receive_outputs(SimpleNamespace(stdout=wire), {'one'}, False, {}, None,
				None, False, None, self.records(), persistent=True)

	def test_incomplete_explicit_batch(self):
		Path('one').write_text('original')
		stamps = {'one': artifact_stamp(os.lstat('one'))}
		wire = BytesIO(b'["unchanged","one"]\n["done",0,null,null]\n')
		with self.assertRaisesRegex(SystemExit, 'missing build output: two'):
			receive_outputs(SimpleNamespace(stdout=wire), {'one', 'two'}, False, stamps,
				None, None, False, None, persistent=True)
		self.assertEqual(Path('one').read_text(), 'original')

	def test_invalid_status_cannot_publish(self):
		for status in (None, False, 0.0, -1, 256):
			wire = BytesIO()
			wire.write(b'["file","result",0,false]\n')
			wire.write(sha256(b'').digest())
			wire.write(json.dumps(['done', status, None, None]).encode() + b'\n')
			wire.seek(0)
			with self.assertRaisesRegex(ValueError, 'invalid build exit status'):
				receive_outputs(SimpleNamespace(stdout=wire), {'result'}, False, {}, None,
					None, False, None, persistent=True)
			self.assertFalse(Path('result').exists())
		self.assertFalse(Path('two').exists())
