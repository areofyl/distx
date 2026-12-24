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
	if 'SECOND_BUILD' in os.environ:
		Path('second-started').touch()
	if not fault:
		os.execvp(command[0], command)
	if fault in ('download', 'drop-build'):
		# Relay the upload plan and READY before cutting the response.
		with subprocess.Popen(command, stdout=subprocess.PIPE) as worker:
			for _ in range(2):
				sys.stdout.buffer.write(worker.stdout.readline())
				sys.stdout.buffer.flush()
			if fault == 'download':
				# One complete file and a partial sibling must both be discarded.
				data = worker.stdout.read(160 * 1024)
				assert len(data) == 160 * 1024
				assert b'["file", "first",' in data and b'["file", "result",' in data
				sys.stdout.buffer.write(data)
				sys.stdout.buffer.flush()
			else:
				wait_for(Path('running').exists)
			worker.stdout.close()
			assert worker.wait(timeout=10) != 0
			Path('interrupted').touch()
		return 255
	if fault == 'kill-build':
		with subprocess.Popen(command) as worker:
			wait_for(Path('running').exists)
			worker.kill()
			worker.wait(timeout=10)
			Path('interrupted').touch()
		return 255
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

	def build(self, fault='', command=('cp', 'input', 'result'), options=()):
		result = subprocess.run([DISTX, 'build', '--host', 'test-host', '--output', 'result',
			*options, *command], cwd=self.project, env=dict(self.env, FAULT=fault),
			stdin=subprocess.DEVNULL, capture_output=True, timeout=20)
		if fault:
			self.assertNotEqual(result.returncode, 0)
			self.assertTrue((self.worker / 'interrupted').exists(), result.stderr)
		else:
			self.assertEqual(result.returncode, 0, result.stderr)
			self.assertEqual(self.output.read_bytes(), self.source.read_bytes())
		return result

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

	def test_first_upload_disconnect(self):
		self.source.write_bytes(os.urandom(512 * 1024))
		sub = self.project / 'sub'
		sub.mkdir()
		(sub / 'copy').write_bytes(self.source.read_bytes())
		(sub / 'copy').chmod(0o755)
		(sub / 'link').symlink_to('../input')
		self.build('upload')
		project = self.workspace()
		tree = project / 'tree'
		self.assertFalse(any(tree.iterdir()))
		self.assertFalse((project / 'manifest.json').exists())
		self.assertFalse((project / 'objects').exists())
		self.assertFalse((project / 'incoming').exists())
		self.build()
		self.assertEqual((tree / 'sub/link').read_bytes(), self.source.read_bytes())
		self.assertEqual(os.readlink(tree / 'sub/link'), '../input')
		self.assertFalse((tree / 'sub/copy').samefile(tree / 'input'))
		self.assertTrue(os.access(tree / 'sub/copy', os.X_OK))
		self.assertFalse(os.access(tree / 'input', os.X_OK))

	def test_existing_outputs_without_manifest(self):
		self.source.write_bytes(os.urandom(512 * 1024))
		self.build('upload')
		tree = self.workspace() / 'tree'
		(tree / 'keep').write_bytes(b'old output')
		self.build()
		self.assertEqual((tree / 'keep').read_bytes(), b'old output')

	def test_worker_killed_during_upload(self):
		self.interrupted_upload('kill-upload')

	def interrupted_build(self, fault):
		self.build()
		self.source.write_bytes(b'replacement')
		# The interrupted process must stop before it can race the retry.
		self.build(fault, ['python3', '-c', """
import fcntl, os, time
from pathlib import Path
if os.environ['FAULT'] == 'drop-build':
	os.close(1)
	os.close(2)
	if os.fork():
		os.wait()
		os._exit(0)
lock = (Path.home() / 'active').open('w')
fcntl.flock(lock, fcntl.LOCK_EX)
Path('result').write_bytes(b'partial')
(Path.home() / 'running').touch()
time.sleep(5)
Path('result').write_bytes(b'late')
"""])
		self.assertEqual(self.output.read_bytes(), b'original')
		with (self.worker / 'active').open() as lock:
			fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
		self.assertFalse((self.workspace() / 'tree/result').exists())
		self.build(command=['sh', '-ec', 'test -f result || cp input result'])

	def test_worker_killed_during_build(self):
		self.interrupted_build('kill-build')

	def test_disconnect_during_quiet_build(self):
		self.interrupted_build('drop-build')

	def test_download_disconnect(self):
		command = ['sh', '-ec', 'head -c 8192 input > first; cp input result']
		options = ['--output', 'first']
		first = self.project / 'first'
		self.build('', command, options)
		self.source.write_bytes(os.urandom(1024 * 1024))
		self.env['DISTX_COMPRESS'] = '1'
		result = self.build('download', command, options)
		self.assertIn(b'truncated transfer', result.stderr)
		self.assertEqual(set(self.project.iterdir()), {first, self.output, self.source})
		self.assertEqual(first.read_bytes(), b'original')
		self.assertEqual(self.output.read_bytes(), b'original')
		self.workspace()
		self.build('', command, options)
		self.assertEqual(first.read_bytes(), self.source.read_bytes()[:8192])

	def overlapping_builds(self, other):
		# Both clients take their local output snapshots before publication.
		# The second request carries different bytes for the same input path.
		self.build()
		self.source.write_bytes(b'first version')
		def start(output, gate, **env):
			command = """
import sys, time
from pathlib import Path
output, gate = sys.argv[1:]
home = Path.home()
(home / (gate + '-running')).touch()
for _ in range(1000):
	if (home / gate).exists():
		break
	time.sleep(0.01)
else:
	sys.exit('timed out waiting for release')
Path(output).write_bytes(Path('input').read_bytes())
"""
			return subprocess.Popen([DISTX, 'build', '--host', 'test-host', '--include', 'input',
				'--output', output, 'python3', '-c', command, output, gate], cwd=self.project,
				env=dict(self.env, FAULT='', **env), stdin=subprocess.DEVNULL, stderr=subprocess.PIPE)

		with start('result', 'release') as first:
			wait_for((self.worker / 'release-running').exists)
			self.source.write_bytes(b'second version')
			with start(other, 'finish', SECOND_BUILD='1') as second:
				wait_for((self.worker / 'second-started').exists)
				with self.assertRaises(BlockingIOError):
					self.workspace()
				self.assertFalse((self.worker / 'finish-running').exists())
				(self.worker / 'release').touch()
				_, error = first.communicate(timeout=15)
				self.assertEqual(first.returncode, 0, error)
				(self.worker / 'finish').touch()
				_, error = second.communicate(timeout=15)
				if other == 'result':
					self.assertNotEqual(second.returncode, 0)
					self.assertIn(b'local output changed during build', error)
				else:
					self.assertEqual(second.returncode, 0, error)
					self.assertEqual((self.project / other).read_bytes(), b'second version')
		self.assertEqual(self.output.read_bytes(), b'first version')
		self.assertEqual((self.workspace() / 'tree/input').read_bytes(), b'second version')
		self.build()

	def test_concurrent_disjoint_outputs(self):
		self.overlapping_builds('other')

	def test_concurrent_same_output(self):
		self.overlapping_builds('result')

if __name__ == '__main__' and sys.argv[1:2] == ['ssh']:
	sys.exit(ssh())
