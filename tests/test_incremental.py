"""Compare a reused distx workspace with a new, independent build after each edit."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
DISTX = ROOT / 'distx'
MAKE = shutil.which('gmake') or 'make'

class Incremental(unittest.TestCase):
	def setUp(self):
		tmp = tempfile.TemporaryDirectory()
		self.addCleanup(tmp.cleanup)
		self.root = Path(tmp.name)
		self.project = self.root / 'project'
		self.worker = self.root / 'worker'
		for directory in (self.project, self.worker, self.root / 'client'):
			directory.mkdir()
		# Use the real CLI and receiver, with a local shell in place of SSH.
		ssh = self.root / 'ssh'
		ssh.write_text("""#!/bin/sh
set -eu
test "$1" = -T && test "$2" = -- && test "$3" = builder || exit 1
export HOME="$WORKER"
cd "$HOME"
case "$4" in
	"if command"*) exec "$TEST_DISTX" worker ;;
esac
exec sh -c "$4"
""")
		ssh.chmod(0o700)
		self.env = dict(os.environ, HOME=str(self.root / 'client'), WORKER=str(self.worker),
			TEST_DISTX=str(DISTX), PATH=str(self.root) + os.pathsep + os.environ['PATH'],
			XDG_RUNTIME_DIR=str(self.root))
		self.connected = False
		for key in ('MAKEFLAGS', 'MAKELEVEL', 'MFLAGS', 'DISTX_DOWNLOAD_KIB', 'CARGO_TARGET_DIR'):
			self.env.pop(key, None)

	def execute(self, cwd, args, success=True):
		result = subprocess.run(args, cwd=cwd, env=self.env, stdin=subprocess.DEVNULL,
			capture_output=True, timeout=90)
		self.assertEqual(result.returncode == 0, success,
			f'{args} in {cwd} exited {result.returncode}\n{os.fsdecode(result.stdout + result.stderr)}')
		return result

	def connect(self):
		self.execute(self.project, [DISTX, 'connect', 'builder'])
		self.addCleanup(self.execute, self.project, [DISTX, 'disconnect', 'builder'])
		self.connected = True

	def compare(self, step, command, output, args=(), success=True):
		# Copy only source inputs. Never seed the reference with the last download.
		with tempfile.TemporaryDirectory(dir=self.root) as tmp:
			clean = Path(tmp) / 'clean'
			shutil.copytree(self.project, clean, symlinks=True)
			(clean / output).unlink(missing_ok=True)
			self.execute(clean, command, success)
			build = self.execute(self.project, [DISTX, 'build', '--host', 'builder', '--verbose',
				'--generic', '--output', output, *command], success)
			self.assertEqual(b'persistent workspace worker' in build.stderr, self.connected, step)
			if not success:
				return
			expected = self.execute(clean, [clean / output, *args]).stdout
			actual = self.execute(self.project, [self.project / output, *args]).stdout
			self.assertEqual(actual, expected, step)
			return actual

	def test_make(self):
		p = self.project
		(p / 'Makefile').write_text("""app: main.o value.o
	$(CC) -o $@ $^
main.o: generated.h
generated.h: version
	printf '#define VERSION "%s"\\n' "$$(cat version)" > $@
%.o: %.c
	$(CC) -MMD -MP -c $< -o $@
-include main.d value.d
""")
		(p / 'main.c').write_text("""#include <stdio.h>
#include "generated.h"
int value(void);
int main(void) { printf("%s %d\\n", VERSION, value()); }
""")
		(p / 'version').write_text('first')
		(p / 'value.h').write_text('#define VALUE 10\n')
		(p / 'value.c').write_text('#include "value.h"\nint value(void) { return VALUE; }\n')
		command = [MAKE, '-j2', 'app']
		self.compare('initial', command, 'app')
		tree, = (self.worker / '.distx/workspaces').glob('*/tree')
		stamp = (tree / 'main.o').stat().st_mtime_ns
		self.compare('no changes', command, 'app')
		header = p / 'value.h'
		original = header.stat()
		header.write_text('#define VALUE 20\n')
		os.utime(header, ns=(original.st_atime_ns, original.st_mtime_ns))
		self.compare('same-size header edit with restored mtime', command, 'app')
		self.assertEqual((tree / 'main.o').stat().st_mtime_ns, stamp)
		(p / 'version').write_text('second')
		self.compare('regenerate header', command, 'app')
		header.rename(p / 'renamed.h')
		(p / 'value.c').write_text('#include "renamed.h"\nint value(void) { return VALUE + 1; }\n')
		self.compare('rename dependency and edit source', command, 'app')
		self.assertFalse((tree / 'value.h').exists())
		last_good = (p / 'app').read_bytes()
		(p / 'renamed.h').unlink()
		self.compare('missing header', command, 'app', success=False)
		self.assertEqual((p / 'app').read_bytes(), last_good)
		(p / 'value.c').write_text('int value(void) { return 42; }\n')
		self.assertEqual(self.compare('remove dependency', command, 'app'), b'second 42\n')
		self.assertFalse((tree / 'renamed.h').exists())

	def test_retarget_header(self):
		# Both headers reach the worker before the first executable is built.
		# Make follows the symlink when checking its prerequisite's mtime.
		self.connect()
		p = self.project
		(p / 'include').mkdir()
		(p / 'Makefile').write_text('app: main.c include/current.h\n\t$(CC) main.c -o app\n')
		(p / 'main.c').write_text('#include <stdio.h>\n#include "include/current.h"\n'
			'int main(void) { puts(VALUE); }\n')
		for version in ('one', 'two'):
			(p / f'{version}.h').write_text(f'#define VALUE "{version}"\n')
		link = p / 'include/current.h'
		for version in ('one', 'two', 'one'):
			link.unlink(missing_ok=True)
			link.symlink_to(f'../{version}.h')
			actual = self.compare(f'link to {version}.h', [MAKE, 'app'], 'app')
			self.assertEqual(actual, f'{version}\n'.encode())
		tree, = (self.worker / '.distx/workspaces').glob('*/tree')
		stamp = (tree / 'app').stat().st_mtime_ns
		self.compare('unchanged link', [MAKE, 'app'], 'app')
		self.assertEqual((tree / 'app').stat().st_mtime_ns, stamp)

	@unittest.skipUnless(shutil.which('cargo') and shutil.which('rustc'), 'needs Cargo and rustc')
	def test_cargo(self):
		self.connect()
		p = self.project
		(p / 'src').mkdir()
		(p / 'lib/src').mkdir(parents=True)
		(p / 'Cargo.toml').write_text("""[package]
name = "app"
version = "0.1.0"
edition = "2021"
[dependencies]
value = { path = "lib" }
""")
		(p / 'lib/Cargo.toml').write_text('[package]\nname="value"\nversion="0.1.0"\nedition="2021"\n')
		(p / 'src/main.rs').write_text('fn main() { println!("{}", value::NUMBER); }\n')
		source = p / 'lib/src/lib.rs'
		command = ['cargo', 'build', '--offline']
		for number in (10, 20, 10):
			source.write_text(f'pub const NUMBER: u32 = {number};\n')
			actual = self.compare(f'local crate returns {number}', command, 'target/debug/app')
			self.assertEqual(actual, f'{number}\n'.encode())

	@unittest.skipUnless((ROOT / 'src/adapters').is_dir(), 'needs both adapter configurations')
	def test_distx(self):
		self.connect()
		shutil.copyfile(ROOT / 'Makefile', self.project / 'Makefile')
		shutil.copytree(ROOT / 'src', self.project / 'src', ignore=shutil.ignore_patterns('__pycache__'))
		for adapters in (0, 1, 0):
			command = [MAKE, '-j2', f'ADAPTERS={adapters}', 'distx']
			help_text = self.compare(f'ADAPTERS={adapters}', command, 'distx', ['--help'])
			self.assertEqual(b'Generic-only build' in help_text, adapters == 0)

if __name__ == '__main__':
	unittest.main()
