"""Test a read-only FUSE source tree over distx. Run from a project root."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from time import monotonic

from run import DISTX, HERE, inventory, send, upload

def history_path(args):
	if not args.history:
		return None
	# Keep hints local and distinct for different workspaces, workers and jobs.
	folder = args.history.resolve()
	if folder == Path.cwd() or Path.cwd() in folder.parents:
		raise ValueError('history directory must be outside the source tree')
	identity = [os.getcwd(), args.host, args.path, args.build]
	if args.replay:
		identity.append(True)
	key = hashlib.sha256(json.dumps(identity).encode()).hexdigest()
	return folder / (key + '.json')

def predict(history, paths):
	if history is None or not history.exists():
		return []
	names = json.loads(history.read_bytes())
	if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
		raise ValueError('invalid prediction history')
	# Only names are remembered. Reapply the current scan and upload fresh bytes.
	return sorted(set(names).intersection(paths))

def remember(history, names):
	history.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
	with tempfile.NamedTemporaryFile(dir=history.parent, delete=False) as tmp:
		try:
			tmp.write(json.dumps(sorted(names)).encode())
			tmp.close()
			os.replace(tmp.name, history)
		finally:
			Path(tmp.name).unlink(missing_ok=True)

def run(args):
	start = monotonic()
	history = history_path(args)
	paths = inventory()
	entries = {name: (st.st_size, bool(st.st_mode & 0o111), st.st_mtime_ns)
		for name, st in paths.items()}
	target = args.path
	allowed = paths if args.build else {args.path}
	digests = None
	if args.replay:
		target = json.loads(Path(args.path).read_bytes())
		if (not isinstance(target, list) or not target or
				not all(isinstance(name, str) and name in paths for name in target)):
			raise ValueError('invalid replay list or missing input')
		allowed = set(target)
		if len(allowed) != len(target):
			raise ValueError('duplicate replay input')
		# Empty files reach EOF from metadata alone, without a fetch.
		digests = {name: hashlib.sha256(b'').digest() for name in target if not paths[name].st_size}
	elif not args.build and args.path not in paths:
		raise ValueError('probe path is missing or excluded')
	command = [DISTX, 'run', '--sync', '--generic', '--host', args.host, 'python3', '-B', 'probe_fs.py']
	predictions = [name for name in predict(history, allowed) if paths[name].st_size]
	planned = set(predictions)
	fetched = set()
	sent = 0
	with subprocess.Popen(command, cwd=HERE / 'worker', stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
		request = [entries, target, args.metadata_only, args.mount, args.build, predictions]
		manifest = send(proc.stdin, json.dumps(request).encode())
		# Stream all predicted files without a per-file worker round trip.
		pushed = sum(upload(proc.stdin, paths, name, digests) for name in predictions)
		proc.stdin.flush()
		for line in proc.stdout:
			kind, data = json.loads(line)
			if kind == 'error':
				raise RuntimeError(data)
			if kind == 'done':
				result = data
				break
			if (kind != 'fetch' or not isinstance(data, str) or data not in allowed or
					args.metadata_only or data in fetched or data in planned):
				raise ValueError('unexpected file request')
			fetched.add(data)
			sent += upload(proc.stdin, paths, data, digests)
			proc.stdin.flush()
		else:
			raise RuntimeError('filesystem worker did not finish')
		proc.stdin.close()
		if proc.wait():
			raise RuntimeError('filesystem worker failed')
	if args.replay:
		if allowed != digests.keys() or result['sha256'] != hashlib.sha256(
				b''.join(digests[name] for name in target)).hexdigest():
			raise ValueError('replay contents differ from uploaded inputs')
	elif args.build:
		if result['sha256'] != args.expect_sha256.lower():
			raise ValueError('output differs from reference: ' + result['sha256'])
	elif (result['size'], result['executable'], result['mtime_ns']) != entries[args.path]:
		raise ValueError('incorrect file metadata')
	elif not args.metadata_only:
		with open(args.path, 'rb') as stream:
			if hashlib.sha256(stream.read()).hexdigest() != result['sha256']:
				raise ValueError('incorrect file contents')
	unused = result.pop('unused')
	if not isinstance(unused, list) or any(type(i) != int or not 0 <= i < len(predictions) for i in unused):
		raise ValueError('invalid worker prediction report')
	used = planned.difference(predictions[i] for i in unused)
	if history:
		remember(history, fetched | used)
	result.update(prefetched=len(predictions), prefetched_bytes=pushed, hits=len(used),
		source_bytes=pushed + sent, mounted=args.mount, eligible=len(paths), manifest_bytes=manifest, fetched=len(fetched),
		fetched_bytes=sent, total_s=round(monotonic()-start, 4))
	print(json.dumps(result))

if __name__ == '__main__':
	parser = argparse.ArgumentParser(description=__doc__)
	parser.add_argument('--host', required=True)
	parser.add_argument('--replay', action='store_true', help='read every path in a history JSON file through unmounted FUSE callbacks')
	parser.add_argument('--history', type=Path, help='learn inputs in this directory outside the source tree')
	parser.add_argument('--mount', action='store_true', help='use a temporary kernel mount on the worker')
	parser.add_argument('--metadata-only', action='store_true')
	parser.add_argument('--expect-sha256', help='reference SHA-256 for an out-of-tree build')
	parser.add_argument('path', help='project file to probe or relative output to verify with --build')
	parser.add_argument('--build', nargs=argparse.REMAINDER,
		help='run a trusted command in a temporary directory with DISTX_SOURCE pointing to the mount')
	args = parser.parse_args()
	if args.replay and (args.mount or args.metadata_only or args.build is not None):
		parser.error('--replay is a separate, unmounted read test')
	if args.history and args.metadata_only:
		parser.error('--metadata-only cannot use prefetch history')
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
