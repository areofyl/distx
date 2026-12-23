"""Measure synchronous file misses over a single distx connection.

Run from the project root. Only use with trusted commands in disposable tests.
Static programs and unhooked calls can miss inputs and still exit successfully.
Use --result with --expect-sha256 to compare against a known-good build.
"""
import argparse
import hashlib
import json
import os
import re
from pathlib import Path
import stat
import subprocess
import sys
from time import monotonic

from worker.files import parent, send

HERE = Path(__file__).resolve().parent
DISTX = HERE.parents[1] / 'distx'

def inventory():
	if Path.cwd() in (Path.home(), Path('/')):
		raise ValueError('choose a project directory')
	raw = subprocess.check_output([DISTX, 'sync', '--dry-run', '--generic', '--print0', '.'])
	paths = {}
	for path in raw.split(b'\0'):
		if path:
			name = os.fsdecode(path)
			info = os.lstat(name)
			if not stat.S_ISREG(info.st_mode):
				raise ValueError('input changed type: ' + name)
			paths[name] = info
	return paths

def upload(stream, paths, name, digests=None):
	expected = paths[name]
	def verify(info):
		if (not os.path.samestat(info, expected) or info.st_ctime_ns != expected.st_ctime_ns
				or info.st_size != expected.st_size):
			raise ValueError('input changed: ' + name)
	with parent('.', name) as (fd, leaf):
		flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
		with os.fdopen(os.open(leaf, flags, dir_fd=fd), 'rb') as f:
			verify(os.fstat(f.fileno()))
			data = f.read()
			verify(os.fstat(f.fileno()))
	if digests is not None:
		digests[name] = hashlib.sha256(data).digest()
	return send(stream, bytes([bool(expected.st_mode & 0o111)]) + data)

def run(args):
	start = monotonic()
	paths = inventory()
	seed = []
	if args.seed:
		seed = list(dict.fromkeys(os.fsdecode(p) for p in args.seed.read_bytes().split(b'\n') if p))
		if not set(seed) <= paths.keys():
			raise ValueError('seed includes missing or excluded paths')
	scanned = monotonic()
	worker = [DISTX, 'run', '--sync', '--generic', '--host', args.host, 'python3', '-B', 'worker.py']
	with subprocess.Popen(worker, cwd=HERE / 'worker', stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
		request = json.dumps([list(paths), seed, args.command, args.result, args.directories]).encode()
		manifest = send(proc.stdin, request)
		initial = sum(upload(proc.stdin, paths, name) for name in seed)
		proc.stdin.flush()
		fetched = set()
		requests = 0
		sent = 0
		for line in proc.stdout:
			event, *fields = json.loads(line)
			if event == 'done':
				status, probes, elapsed, digest = fields
				break
			if event != 'fetch' or len(fields) != 1 or not isinstance(fields[0], list) or not fields[0]:
				raise ValueError('invalid demand request')
			requests += 1
			for name in fields[0]:
				if not isinstance(name, str) or name not in paths or name in fetched:
					raise ValueError('invalid demand path')
				fetched.add(name)
				if args.verbose:
					print('fetch', repr(name), file=sys.stderr)
				sent += upload(proc.stdin, paths, name)
			proc.stdin.flush()
		else:
			raise RuntimeError('worker did not finish')
		proc.stdin.close()
		if proc.wait():
			raise RuntimeError('worker failed')
	print(json.dumps(dict(status=status, eligible=len(paths), manifest_bytes=manifest,
		seed_files=len(seed), seed_bytes=initial, probes=probes, requests=requests, fetched=len(fetched),
		fetched_bytes=sent, scan_s=round(scanned-start, 4), command_s=elapsed,
		total_s=round(monotonic()-start, 4), sha256=digest)))
	if not status and args.expect_sha256 and digest != args.expect_sha256.lower():
		sys.exit('demand: command succeeded but output differs from the reference')
	return status if status >= 0 else 128 - status

if __name__ == '__main__':
	parser = argparse.ArgumentParser(description=__doc__)
	parser.add_argument('--host', required=True)
	parser.add_argument('--seed', type=Path, help='optional list of inputs to send up front')
	parser.add_argument('--result', help='report the SHA-256 of this worker output')
	parser.add_argument('--expect-sha256', help='fail on a different result hash')
	parser.add_argument('--directories', action='store_true', help='fetch direct children on directory listing')
	parser.add_argument('--verbose', action='store_true')
	parser.add_argument('command', nargs='+')
	args = parser.parse_args()
	if args.expect_sha256 is not None and (not args.result or not re.fullmatch('[a-fA-F0-9]{64}', args.expect_sha256)):
		parser.error('--expect-sha256 requires --result and a 64-digit hexadecimal hash')
	try:
		sys.exit(run(args))
	except (OSError, ValueError, RuntimeError) as error:
		sys.exit('demand: ' + str(error))
