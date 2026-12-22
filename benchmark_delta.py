"""Replay the workspace artifact protocol offline using two saved files."""

import argparse
import json
import os
import sys
from io import BytesIO
from pathlib import Path
from statistics import median
from time import perf_counter

from src import sync
from benchmark_patch import encode_patch, expand_patch


def replay(basis, target, executable, compress, patch_level=None):
	basis.seek(0)
	info = os.fstat(basis.fileno())
	signatures = []
	start = perf_counter()
	digest = sync.fingerprint(basis, signatures, info.st_size)
	signed = perf_counter()

	# Only a worker without cached signatures needs this JSON list.
	signature_stats = len(signatures), len(json.dumps(signatures))
	local = [info.st_size, bool(info.st_mode & 0o111), digest, signatures]
	source = BytesIO(target)
	wire = BytesIO()
	timings = dict(chunks=0, compression=0)
	worker = perf_counter()
	# Mirror the worker's unchanged-output shortcut before encoding a delta.
	if local[:2] == [len(target), executable] and sync.fingerprint(source) == digest:
		return (0, len(target), *signature_stats), (signed - start, perf_counter() - worker, 0, 0, 0)
	source.seek(0)
	sent = sync.send_blocks(source, wire, len(target), compress, local, verify=True, timings=timings)
	if wire.tell() != sent:
		sys.exit('Incorrect sender byte count')
	wire.seek(0)
	if patch_level is not None:
		# Model a worker with a saved copy. Charge its read and digest check
		# to the sender, and use the client's own file during reconstruction.
		basis.seek(0)
		wire = encode_patch(wire, target, basis.read(), digest, patch_level)
		sent = len(wire.getbuffer())
	encoded = perf_counter()

	if patch_level is not None:
		wire = expand_patch(wire, basis, len(target))
	rebuilt = BytesIO()
	received, reused = sync.receive_blocks(wire, rebuilt, len(target), basis, verify=True)
	finished = perf_counter()
	if received != wire.tell() or wire.read(1):
		sys.exit('Transfer byte counts disagree')
	if rebuilt.getbuffer() != target:
		sys.exit('Reconstructed output differs from AFTER')
	return (sent, reused, *signature_stats), (signed - start, encoded - worker, timings['chunks'],
		timings['compression'], finished - encoded)


def summarize(results):
	counts = results[0][0]
	if any(row[0] != counts for row in results):
		sys.exit('Transfer size, reuse or signatures changed between runs')
	timings = [median(values) * 1000 for values in zip(*(row[1] for row in results))]
	return counts, timings


def compare_sizes(basis, target, executable, compress, runs):
	from unittest.mock import patch

	caps = [1024, 2048, 4096, 8192]
	results = {cap: [] for cap in caps}
	for i in range(runs):
		# Alternate order and scope the override to one offline replay. Signing,
		# sending and receiving must agree on the cap for variable-length chunks.
		for cap in (caps if i % 2 == 0 else reversed(caps)):
			with patch.object(sync, 'artifact_block', lambda size: cap):
				results[cap].append(replay(basis, target, executable, compress))

	print(f'Verified {runs} {"run" if runs == 1 else "runs"} per cap. Timings are medians in ms.')
	print('Signature bytes count the uncached JSON list separately from the delta.')
	print('Cap (KiB)  Signatures   Sig bytes  Delta bytes  Reused bytes     Sign   Worker  Rebuild')
	for cap in caps:
		(sent, reused, count, metadata), times = summarize(results[cap])
		sign, worker, _, _, rebuild = times
		print(f'{cap // 1024:9} {count:11,} {metadata:11,} {sent:12,} {reused:13,}'
			f' {sign:8.2f} {worker:8.2f} {rebuild:8.2f}')


def compare_patches(basis, target, executable, runs):
	modes = [None, 1, 6]
	results = {level: [] for level in modes}
	for i in range(runs):
		for level in (modes if i % 2 == 0 else reversed(modes)):
			results[level].append(replay(basis, target, executable, True, level))

	print(f'Patch modes require a verified {os.fstat(basis.fileno()).st_size:,}-byte worker copy.')
	print(f'Verified {runs} {"replay" if runs == 1 else "replays"} per mode. Timings are medians in ms.')
	print('Mode          Delta bytes   Savings    Worker   Rebuild')
	for level in modes:
		(sent, _, _, _), times = summarize(results[level])
		if level is None:
			baseline = sent
		savings = 100 * (1 - sent / baseline) if baseline else 0
		label = 'Current' if level is None else f'Patch zlib {level}'
		print(f'{label:<13} {sent:11,} {savings:8.2f}% {times[1]:9.2f} {times[4]:9.2f}')


def main():
	parser = argparse.ArgumentParser(description=__doc__)
	mode = parser.add_mutually_exclusive_group()
	mode.add_argument('--compare-sizes', action='store_true', help='compare 1, 2, 4 and 8 KiB chunk caps')
	mode.add_argument('--compare-patches', action='store_true', help='test compressed differences for unmatched chunks')
	args = parser.parse_args()
	runs = os.environ.get('RUNS', '5')
	if not runs.isascii() or not runs.isdecimal() or int(runs) < 1:
		sys.exit('RUNS must be a positive integer')
	runs = int(runs)
	compress = os.environ.get('DISTX_COMPRESS') != '0'
	if args.compare_patches and not compress:
		sys.exit('Patch comparison requires compression. Unset DISTX_COMPRESS or set it to 1.')
	before = Path(os.environ.get('BEFORE', '.distx-test/delta/before/git'))
	after = Path(os.environ.get('AFTER', '.distx-test/delta/after/git'))
	if not before.is_file() or not after.is_file():
		goal = 'benchmark-delta-sizes' if args.compare_sizes else 'benchmark-delta'
		if args.compare_patches:
			goal = 'benchmark-delta-patches'
		sys.exit(f'Supply two saved files with make {goal} BEFORE=old AFTER=new')

	target = after.read_bytes()
	executable = bool(after.stat().st_mode & 0o111)
	full = sync.send_blocks(BytesIO(target), BytesIO(), len(target), compress, verify=True)
	print(f'{before} -> {after}')
	compression = 'on' if compress else 'off'
	with before.open('rb') as basis:
		if args.compare_sizes or args.compare_patches:
			print(f'Full transfer    {full:>12,} bytes (compression {compression})')
			if args.compare_patches:
				return compare_patches(basis, target, executable, runs)
			return compare_sizes(basis, target, executable, compress, runs)
		results = [replay(basis, target, executable, compress) for _ in range(runs)]
	(sent, reused, _, _), times = summarize(results)

	print(f'Verified {runs} {"run" if runs == 1 else "runs"}, compression {compression}')
	print(f'Full transfer    {full:>12,} bytes')
	difference = 100 * (sent / full - 1)
	print(f'Delta transfer   {sent:>12,} bytes ({difference:+.2f}% vs full)')
	print(f'Reused locally   {reused:>12,} of {len(target):,} bytes')
	print('Median local timings')
	labels = ('Basis signatures', 'Worker processing', '  Chunking and matching',
		'  Compression', 'Reconstruction and verification')
	for label, elapsed in zip(labels, times):
		print(f'{label:<32} {elapsed:>9.2f} ms')


if __name__ == '__main__':
	try:
		main()
	except OSError as error:
		sys.exit(str(error))
