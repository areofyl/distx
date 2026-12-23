"""Client publication and ownership tests with an isolated project and home."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from src.artifacts import InstalledOutputs, artifact_stamp, publish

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
		return InstalledOutputs('example', {}, True, set())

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
