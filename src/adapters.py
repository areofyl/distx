"""Optional build tool hints. Generic workspaces bypass all of these."""
import json
import os
from pathlib import Path
import re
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
