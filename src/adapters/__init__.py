"""Optional build tool hints. Generic workspaces bypass all of these."""
import json
import os
from pathlib import Path
import re
import stat
import sys

def remote_cargo(host):
	override = os.environ.get('DISTX_REMOTE_CARGO')
	if override:
		return override
	path = Path.home() / '.distx' / 'cargo.json'
	try:
		tools = json.loads(path.read_text(encoding='utf-8'))
	except FileNotFoundError:
		return 'cargo'
	except ValueError as error:
		raise ValueError(f'{path}: {error}') from error
	if not isinstance(tools, dict):
		raise ValueError(f'{path}: expected a map of SSH hosts to Cargo executables')
	tool = tools.get(host, 'cargo')
	if not isinstance(tool, str) or not tool.strip() or '\0' in tool:
		raise ValueError(f'{path}: expected a Cargo executable for {host}')
	return tool

def prepare(command, host, automatic, verbose):
	# Identify the tool before replacing its path with a host wrapper.
	tool = Path(command[0]).name
	if command[0] == 'cargo' and command[1:2] in (['build'], ['check']):
		command[0] = remote_cargo(host)
		if verbose:
			print(f'[distx] Remote Cargo: {command[0]}', file=sys.stderr)
	if (automatic and tool == 'cargo' and command[1:2] == ['build']
			and not any(arg.startswith('--message-format') for arg in command)):
		command.insert(2, '--message-format=json-render-diagnostics')
		return 'cargo'
	return None

def force_build(command):
	return Path(command[0]).name in ('make', 'gmake') and any(
		arg == '--always-make' or re.match(r'^-[^-]*B', arg) for arg in command[1:])

def product_identity(command):
	# A leading Make job count may change between builds of the same targets.
	# Only normalize output discovery history, never the command itself.
	if Path(command[0]).name not in ('make', 'gmake'):
		return command
	args = command.copy()
	if len(args) > 1 and re.fullmatch(r'(-j|--jobs=)[1-9][0-9]*', args[1]):
		args[1] = None
	elif (len(args) > 2 and args[1] in ('-j', '--jobs') and
			re.fullmatch(r'[1-9][0-9]*', args[2])):
		args[1:3] = [None]
	return args

def cargo_line(line, root, artifacts, relay):
	try:
		record = json.loads(line)
	except ValueError:
		relay(line)
		return
	if not isinstance(record, dict) or record.get('reason') != 'compiler-artifact' or not record.get('executable'):
		return
	if not set(record['target']['kind']).intersection(('bin', 'example')):
		return
	name = os.path.relpath(record['executable'], root)
	if name.startswith('target/'):
		artifacts.add(name)
	else:
		relay(b'distx: skipping binary outside target/. Use --output for a custom path.\n', 'stderr')

# Only built-in parsers can be requested over the wire.
PARSERS = {'cargo': cargo_line}

# Treat these as hints only. A caller can request any safe path explicitly.
INTERMEDIATE = {'cache', 'tmp', 'temp', 'obj', 'objects', 'deps', 'incremental',
	'cmakefiles', 'node_modules', '__pycache__'}
OUTPUT_DIRS = {'bin', 'dist', 'out', 'output', 'release', 'build', 'target', 'lib'}
SKIP_SUFFIXES = ('.o', '.obj', '.lo', '.bc', '.rlib', '.rmeta', '.d', '.dep', '.tmp',
	'.log', '.lock', '.pyc', '.class', '.pdb', '.map', '.dwo', '.part')
LIBRARIES = ('.so', '.a', '.lib', '.dll', '.dylib')
PACKAGES = ('.zip', '.pyz', '.jar', '.war', '.whl', '.apk', '.tar', '.tar.gz', '.tgz',
	'.tar.xz', '.tar.bz2', '.tar.zst', '.deb', '.rpm', '.appimage')

def intermediate(path):
	dirs = {part.lower() for part in path.parts[:-1]}
	return (dirs & INTERMEDIATE or path.name.lower().endswith(SKIP_SUFFIXES))

def product_hint(path):
	leaf = path.name.lower()
	if leaf.endswith(LIBRARIES + PACKAGES) or ('.so.' in leaf and
			all(part.isdigit() for part in leaf.rsplit('.so.', 1)[1].split('.'))):
		return True
	return (leaf.endswith(('.bin', '.exe')) or not path.suffix) and any(
		part.lower() in OUTPUT_DIRS for part in path.parts[:-1])

def product(root, path, mode):
	if intermediate(path):
		return False
	try:
		fd = os.open(root / path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
		with os.fdopen(fd, 'rb') as f:
			if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
				return False
			header = f.read(18)
	except OSError:
		return False
	# ELF relocatable objects can carry execute bits even when intermediate.
	if header.startswith(b'\x7fELF'):
		return header[16:18] in (b'\x02\0', b'\x03\0', b'\0\x02', b'\0\x03')
	if mode & 0o111 or header.startswith((b'MZ', b'\0asm', b'\xcf\xfa\xed\xfe', b'\xfe\xed\xfa\xcf')):
		return True
	return product_hint(path)
