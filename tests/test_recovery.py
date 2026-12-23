"""Exercise the real CLI and embedded receiver through a fault-injecting SSH shim."""
import fcntl
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import time
import unittest

DISTX = Path(__file__).resolve().parents[1] / 'distx'

def wait_for(condition):
	deadline = time.monotonic() + 10
	while not condition():
		if time.monotonic() >= deadline:
			raise TimeoutError('worker did not reach the expected checkpoint')
		time.sleep(0.01)

def ssh():
	assert sys.argv[2:-1] == ['-T', '--', 'test-host']
	os.environ['HOME'] = os.environ['WORKER']
	os.chdir(os.environ['HOME'])
	command = shlex.split(sys.argv[-1])
	fault = os.environ['FAULT']
	if not fault:
		os.execvp(command[0], command)
	# Relay the request and local output list, then cut a later input block.
	with subprocess.Popen(command, stdin=subprocess.PIPE) as worker:
		stream = sys.stdin.buffer
		for _ in range(2):
			worker.stdin.write(stream.readline())
			worker.stdin.flush()
		data = stream.read(224 * 1024)
		assert len(data) == 224 * 1024
		worker.stdin.write(data)
		worker.stdin.flush()
		if fault == 'kill-upload':
			wait_for(lambda: any(Path('.distx/workspaces').glob('*/incoming/*/0')))
			worker.kill()
		else:
			assert fault == 'upload'
		worker.stdin.close()
		assert worker.wait(timeout=10) != 0
		Path('interrupted').touch()
	return 255

class Recovery(unittest.TestCase):
	def setUp(self):
		tmp = tempfile.TemporaryDirectory()
		self.addCleanup(tmp.cleanup)
		root = Path(tmp.name)
		self.worker = root / 'worker'
		self.project = root / 'project'
		for folder in (self.worker, self.project, root / 'client'):
			folder.mkdir()
		shim = root / 'ssh'
		shim.write_text('#!/bin/sh\nexec python3 -B "$SHIM" ssh "$@"\n')
		shim.chmod(0o700)
		self.env = dict(os.environ, HOME=str(root / 'client'), WORKER=str(self.worker),
			PATH=str(root) + os.pathsep + os.environ['PATH'], SHIM=str(Path(__file__).resolve()),
			DISTX_COMPRESS='0', XDG_RUNTIME_DIR=str(root))
		self.env.pop('DISTX_DOWNLOAD_KIB', None)
		self.source = self.project / 'input'
		self.output = self.project / 'result'
		self.source.write_bytes(b'original')

	def build(self, fault=''):
		result = subprocess.run([DISTX, 'build', '--host', 'test-host', '--output', 'result',
			'cp', 'input', 'result'], cwd=self.project, env=dict(self.env, FAULT=fault),
			stdin=subprocess.DEVNULL, capture_output=True, timeout=20)
		if fault:
			self.assertNotEqual(result.returncode, 0)
			self.assertTrue((self.worker / 'interrupted').exists(), result.stderr)
		else:
			self.assertEqual(result.returncode, 0, result.stderr)
			self.assertEqual(self.output.read_bytes(), self.source.read_bytes())

	def workspace(self):
		project, = (self.worker / '.distx/workspaces').glob('?' * 64)
		with (project / 'lock').open() as lock:
			fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
		return project

	def interrupted_upload(self, fault):
		self.build()
		project = self.workspace()
		manifest = (project / 'manifest.json').read_bytes()
		original = set(project.iterdir())
		objects = set((project / 'objects').glob('*/*'))
		self.source.write_bytes(os.urandom(512 * 1024))
		self.build(fault)
		self.assertEqual(self.workspace(), project)
		self.assertEqual((project / 'manifest.json').read_bytes(), manifest)
		self.assertEqual((project / 'tree/input').read_bytes(), b'original')
		self.assertEqual(self.output.read_bytes(), b'original')
		self.assertEqual(set((project / 'objects').glob('*/*')), objects)
		self.build()
		self.assertEqual(set(project.iterdir()), original)
		# Repair a modified input from the new cache entry on a subsequent build.
		(project / 'tree/input').write_bytes(b'damaged')
		self.build()

	def test_upload_disconnect(self):
		self.interrupted_upload('upload')

	def test_worker_killed_during_upload(self):
		self.interrupted_upload('kill-upload')

if __name__ == '__main__' and sys.argv[1:2] == ['ssh']:
	sys.exit(ssh())
