"""Run alternating local and distributed builds with identical Make settings."""

import os
import resource
import subprocess
import sys
import time
from collections import Counter
from statistics import median


def positive(name, default):
	value = os.environ.get(name, str(default))
	if not value.isascii() or not value.isdecimal() or int(value) < 1:
		sys.exit(f"{name} must be a positive integer")
	return int(value)


def cpu_seconds():
	usage = resource.getrusage(resource.RUSAGE_CHILDREN)
	return usage.ru_utime + usage.ru_stime


def benchmark(make, jobs, files, hosts):
	env = dict(os.environ, DISTX_HOSTS=hosts)
	# Give each timed build its own jobserver and prevent a host override.
	for key in ("MAKEFLAGS", "MFLAGS", "MAKEOVERRIDES", "DISTX_HOST"):
		env.pop(key, None)
	cmd = [make, f"-j{jobs}", "benchmark", f"FILES={files}", "TEST_CC=./distx run --adapters --verbose cc"]
	cpu_start = cpu_seconds()
	start = time.monotonic()
	proc = subprocess.run(cmd, env=env, capture_output=True, text=True)
	elapsed = time.monotonic() - start
	cpu = cpu_seconds() - cpu_start
	if proc.returncode:
		sys.stderr.write(proc.stdout + proc.stderr)
		sys.exit(proc.returncode)

	# The final invocation links all the objects locally.
	prefix = "[distx] Executing on "
	log = proc.stderr.splitlines()
	hosts_used = [line[len(prefix):] for line in log if line.startswith(prefix)]
	if len(hosts_used) != files + 1 or hosts_used[-1] != "localhost":
		sys.exit("Unexpected host log. Cannot separate compilation and linking.")
	for line in log:
		if not line.startswith(prefix):
			print(line, file=sys.stderr)
	return elapsed, cpu, 100 * cpu / elapsed, Counter(hosts_used[:-1])


def counts(totals):
	return " ".join(f"{host}={n}" for host, n in sorted(totals.items()))


def main():
	files = positive("FILES", 120)
	runs = positive("RUNS", 3)
	jobs = positive("JOBS", 12)
	hosts = os.environ.get("DISTX_HOSTS", "").strip()
	if not any(entry.split("/")[0] != "localhost" for entry in hosts.split()):
		sys.exit('Set DISTX_HOSTS to include a worker, e.g. DISTX_HOSTS="localhost/11 foo/1" make compare')

	print(f"{files} files, {jobs} parallel jobs, {runs} runs per configuration")
	print(f"Distributed hosts: {hosts}")
	print("CPU includes local build processes only. 100% represents one core.")
	print(f"{'Run':>6}  {'Mode':<12} {'Wall':>9} {'CPU time':>10} {'CPU':>7}  Compilations")
	modes = {"Local": f"localhost/{jobs}", "Distributed": hosts}
	results = {mode: [] for mode in modes}
	for run in range(1, runs + 1):
		for mode, workers in modes.items():
			print(f"{run:6}  {mode:<12}", end="", flush=True)
			row = benchmark(sys.argv[1], jobs, files, workers)
			results[mode].append(row)
			wall, cpu, load, used = row
			print(f" {wall:8.3f}s {cpu:9.2f}s {load:6.1f}%  {counts(used)}")

	print("\nMedians and total compilations")
	times = {}
	for mode, rows in results.items():
		wall, cpu, load, used = zip(*rows)
		times[mode] = median(wall)
		totals = sum(used, Counter())
		print(f"        {mode:<12} {times[mode]:8.3f}s {median(cpu):9.2f}s {median(load):6.1f}%  {counts(totals)}")
		if mode == "Distributed" and len(totals) == 1 and "localhost" in totals:
			sys.exit("No remote compilations were observed. Increase FILES or check DISTX_HOSTS.")

	ratio = times["Distributed"] / times["Local"]
	direction = "less" if ratio < 1 else "more"
	print(f"Distributed speedup: {1 / ratio:.3f}x ({abs(ratio - 1):.1%} {direction} wall time)")


if __name__ == "__main__":
	main()
