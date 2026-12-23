"""Client publication and ownership tests with an isolated project and home."""
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from src.artifacts import InstalledOutputs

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
				state.remember([name])
		self.assertEqual(set(self.records().stamps), {'one', 'two'})
