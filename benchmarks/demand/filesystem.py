"""Test a read-only FUSE source tree over distx. Run from a project root."""
import argparse
import hashlib
import json
import re
import subprocess
import sys
from time import monotonic

from run import DISTX, HERE, inventory, send, upload

def run(args):
	start = monotonic()
	paths = inventory()
	entries = {name: (st.st_size, bool(st.st_mode & 0o111), st.st_mtime_ns)
		for name, st in paths.items()}
	if not args.build and args.path not in paths:
		raise ValueError('probe path is missing or excluded')
	command = [DISTX, 'run', '--sync', '--generic', '--host', args.host, 'python3', '-B', 'probe_fs.py']
	fetched = set()
	sent = 0
	with subprocess.Popen(command, cwd=HERE / 'worker', stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
		manifest = send(proc.stdin, json.dumps([entries, args.path, args.metadata_only, args.mount, args.build]).encode())
		proc.stdin.flush()
		for line in proc.stdout:
			kind, data = json.loads(line)
			if kind == 'error':
				raise RuntimeError(data)
			if kind == 'done':
				result = data
				break
			if (kind != 'fetch' or not isinstance(data, str) or data not in paths or
					(not args.build and data != args.path) or args.metadata_only or data in fetched):
				raise ValueError('unexpected file request')
			fetched.add(data)
			sent += upload(proc.stdin, paths, data)
			proc.stdin.flush()
		else:
			raise RuntimeError('filesystem worker did not finish')
		proc.stdin.close()
		if proc.wait():
			raise RuntimeError('filesystem worker failed')
	if args.build:
		if result['sha256'] != args.expect_sha256.lower():
			raise ValueError('output differs from reference: ' + result['sha256'])
	elif (result['size'], result['executable'], result['mtime_ns']) != entries[args.path]:
		raise ValueError('incorrect file metadata')
	elif not args.metadata_only:
		with open(args.path, 'rb') as stream:
			if hashlib.sha256(stream.read()).hexdigest() != result['sha256']:
				raise ValueError('incorrect file contents')
	result.update(mounted=args.mount, eligible=len(paths), manifest_bytes=manifest, fetched=len(fetched),
		fetched_bytes=sent, total_s=round(monotonic()-start, 4))
	print(json.dumps(result))

if __name__ == '__main__':
	parser = argparse.ArgumentParser(description=__doc__)
	parser.add_argument('--host', required=True)
	parser.add_argument('--mount', action='store_true', help='use a temporary kernel mount on the worker')
	parser.add_argument('--metadata-only', action='store_true')
	parser.add_argument('--expect-sha256', help='reference SHA-256 for an out-of-tree build')
	parser.add_argument('path', help='project file to probe or relative output to verify with --build')
	parser.add_argument('--build', nargs=argparse.REMAINDER,
		help='run a trusted command in a temporary directory with DISTX_SOURCE pointing to the mount')
	args = parser.parse_args()
	if args.build is not None:
		if not args.build or not args.mount or args.metadata_only:
			parser.error('--build requires --mount and a command')
		if not re.fullmatch('[a-fA-F0-9]{64}', args.expect_sha256 or ''):
			parser.error('--build requires --expect-sha256 with the reference output digest')
	elif args.expect_sha256:
		parser.error('--expect-sha256 requires --build')
	try:
		run(args)
	except (OSError, ValueError, RuntimeError) as error:
		sys.exit('filesystem: ' + str(error))
