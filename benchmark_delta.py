"""Replay the workspace artifact protocol offline using two saved files."""

import os
import sys
from io import BytesIO
from pathlib import Path
from statistics import median
from time import perf_counter

from src.sync import fingerprint, receive_blocks, send_blocks


def replay(basis, target, executable, compress):
	info = os.fstat(basis.fileno())
	basis.seek(0)
	signatures = []
	start = perf_counter()
	digest = fingerprint(basis, signatures, info.st_size)
	signed = perf_counter()

	local = [info.st_size, bool(info.st_mode & 0o111), digest, signatures]
	source = BytesIO(target)
	wire = BytesIO()
	timings = dict(chunks=0, compression=0)
	# Mirror the worker's unchanged-output shortcut before encoding a delta.
	if local[:2] == [len(target), executable] and fingerprint(source) == digest:
		return 0, len(target), (signed - start, perf_counter() - signed, 0, 0, 0)
	source.seek(0)
	sent = send_blocks(source, wire, len(target), compress, local, verify=True, timings=timings)
	encoded = perf_counter()

	wire.seek(0)
	rebuilt = BytesIO()
	received, reused = receive_blocks(wire, rebuilt, len(target), basis, verify=True)
	finished = perf_counter()
	if sent != received or sent != wire.tell() or wire.read(1):
		sys.exit('Transfer byte counts disagree')
	if rebuilt.getbuffer() != target:
		sys.exit('Reconstructed output differs from AFTER')
	return sent, reused, (signed - start, encoded - signed, timings['chunks'],
		timings['compression'], finished - encoded)


def main():
	runs = os.environ.get('RUNS', '5')
	if not runs.isascii() or not runs.isdecimal() or int(runs) < 1:
		sys.exit('RUNS must be a positive integer')
	compress = os.environ.get('DISTX_COMPRESS') != '0'
	before = Path(os.environ.get('BEFORE', '.distx-test/delta/before/git'))
	after = Path(os.environ.get('AFTER', '.distx-test/delta/after/git'))
	if not before.is_file() or not after.is_file():
		sys.exit('Supply two saved files with make benchmark-delta BEFORE=old AFTER=new')

	target = after.read_bytes()
	executable = bool(after.stat().st_mode & 0o111)
	full = send_blocks(BytesIO(target), BytesIO(), len(target), compress, verify=True)
	with before.open('rb') as basis:
		results = [replay(basis, target, executable, compress) for _ in range(int(runs))]
	sent, reused, _ = results[0]
	if any(row[:2] != (sent, reused) for row in results):
		sys.exit('Transfer size or reuse changed between runs')

	print(f'{before} -> {after}')
	print(f'Verified {runs} {"run" if int(runs) == 1 else "runs"}, compression {"on" if compress else "off"}')
	print(f'Full transfer    {full:>12,} bytes')
	difference = 100 * (sent / full - 1)
	print(f'Delta transfer   {sent:>12,} bytes ({difference:+.2f}% vs full)')
	print(f'Reused locally   {reused:>12,} of {len(target):,} bytes')
	print('Median local timings')
	labels = ('Basis signatures', 'Worker processing', '  Chunking and matching',
		'  Compression', 'Reconstruction and verification')
	for label, values in zip(labels, zip(*(row[2] for row in results))):
		print(f'{label:<32} {median(values) * 1000:>9.2f} ms')


if __name__ == '__main__':
	try:
		main()
	except OSError as error:
		sys.exit(str(error))
