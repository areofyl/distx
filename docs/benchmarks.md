# Benchmarking distx

On one M900 worker, distx took less time than distcc on every forced rebuild of Git and zlib with unchanged inputs.
Distcc finished every Git version edit and every unchanged build sooner.
For a useful comparison on your own project, measure the builds you run most often.

## Git and zlib results

These [recorded measurements](../benchmarks/recheck.csv) compare distx `e51192c` with distcc 3.4.
Both used eight jobs and the same AArch64 Linux cross-compiler on an OpenBSD amd64 worker over Tailscale.
The client ran AArch64 Linux.

Distx ran the build in a [remote workspace](architecture.md#what-happens-during-a-workspace-build) with an established connection, compression and native chunk matching.
Distcc ran Make, preprocessing and linking or archiving on the client, with LZO compression and local compilation fallback disabled.
The measurements predate `--reuse-output`.

Times are medians from command launch until the result was available locally.
Each pair ran the same build once with each tool.
The last column counts pairs in which distx finished first.

| Project | Build | distx | distcc | distx wins |
| --- | --- | ---: | ---: | ---: |
| Git 2.56.1 | Fresh workspace | 71.63 s | 123.37 s | 2/2 |
| Git | Forced rebuild | 21.61 s | 127.51 s | 2/2 |
| Git | Version string edit | 2.381 s | 794 ms | 0/8 |
| Git | No changes | 1.415 s | 305 ms | 0/6 |
| zlib 1.4 | Fresh workspace | 3.779 s | 2.888 s | 2/6 |
| zlib | Forced rebuild | 1.412 s | 3.892 s | 6/6 |
| zlib | Changed header and forced rebuild | 1.663 s | 2.528 s | 5/6 |
| zlib | Source edit | 187 ms | 217 ms | 4/6 |
| zlib | First unchanged build | 43.11 ms | 3.04 ms | 0/6 |
| zlib with debug info | Source edit | 334 ms | 1.475 s | 8/8 |

Fresh builds used new directories with operating system caches enabled.
Forced rebuilds used Make's `-B` flag in existing workspaces.
The zlib benchmark Makefile lacked header dependency tracking, so the header change also required `-B`.

### What the medians hide

Only two pairs measured each Git full-build case, so those results say little about variability.
For zlib source edits, two distx runs and one distcc run exceeded a second despite medians near 200 ms.
The [full report](../benchmarks/recheck.md) covers all 85 pairs, compiler flags and output checks.
Standard zlib archives matched byte for byte.
The Git executables differed and passed the recorded functional checks.

### Why fewer bytes can still take longer

During forced Git rebuilds, distx recompiled on the worker and skipped the identical executable download.
Distcc transferred 54.23 MB of compressed inputs and objects per build.
On Git version edits, distx moved a median of 40.1 kB against distcc's 74.5 kB, yet took about three times as long.
A distx build with no edits already took longer than a typical distcc edit.

The byte counts cover file payloads in both directions.
They exclude manifests, chunk signatures, control messages and transport overhead.

## Measure a workspace build

Use the [quickstart Makefile](quickstart.md#build-a-makefile-project) or replace `build/hello` with your project's output and target.
Run from the project root with distx on your PATH and replace `builder` with a trusted SSH host.
Review the file list before connecting.

```sh
distx sync --dry-run .
distx connect builder
distx run --host builder --output build/hello make -j8 build/hello
time distx run --host builder --output build/hello make -j8 build/hello
time distx run --host builder --output build/hello make -j8 -B build/hello
distx disconnect builder
```

The first build prepares the workspace.
The timed commands measure an unchanged build and a forced rebuild.
Use `--output` to ensure Make runs each time.
Add `--profile` to a separate run to see where time goes.

For a distcc comparison, follow the [zlib setup and commands](../benchmarks/zlib.md#how-to-repeat-the-comparison) and the [recorded trial order](../benchmarks/recheck.md#how-we-measured).
Keep a separate build tree for each tool, alternate which goes first and keep slow runs.
Check that the resulting programs work outside the timed interval.
Include a local build if you want to know whether distributing the work saves time.

## Run the built-in benchmarks

Run these targets from the distx checkout with GNU Make.

### Individual C compilations

```sh
make
DISTX_HOST=localhost make -j4 benchmark FILES=4
DISTX_HOSTS="localhost/2 builder/2" make -j4 compare FILES=4 RUNS=3
```

`benchmark` generates 2,000 functions per file, compiles each file through distx, then links and runs a local check.
`compare` alternates local-only and pooled distx builds and reports median wall time and compilation counts by host.
Its CPU figures cover only the client.
The worker must produce objects compatible with the [local target](configuration.md#choose-a-remote-c-compiler).
Neither target invokes distcc or measures workspace sync.

### Output transfers

Save two versions of the same binary and substitute their paths for `old` and `new`.

```sh
make benchmark-delta BEFORE=old AFTER=new RUNS=5
make benchmark-delta-sizes BEFORE=old AFTER=new RUNS=5
make benchmark-delta-patches BEFORE=old AFTER=new RUNS=5
```

These targets replay the transfer locally and verify that reconstruction produces the new file exactly.
They measure payload size and local processing time without SSH or compilation.
The last two compare chunk sizes and compression levels for binary patches, respectively.
Leave [compression](configuration.md#set-compression) enabled for the patch comparison.
