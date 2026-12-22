# zlib 1.4 on two machines

On this pair of machines, local compilation had the lowest median time for
every build that required compilation. Among the remote options, distcc was
faster on first builds and one-file edits. The distx workspace was faster
when we forced a full rebuild of a project already on the worker.

## Median wall time

Each cell is the median of five runs in seconds. The [raw measurements](zlib.csv)
include archive sizes, SHA-256 digests, distcc job counts and download decisions.
The distx client used commit `352ab24`.

| Build | Local | distcc | distx |
| --- | ---: | ---: | ---: |
| First build in a fresh directory | 0.437 | 2.300 | 4.560 |
| No changes | 0.0024 | 0.0024 | 0.193 |
| One comment edit, identical archive | 0.063 | 0.197 | 0.327 |
| One source edit, changed archive | 0.058 | 0.222 | 0.970 |
| Forced full rebuild, identical archive | 0.468 | 3.130 | 1.665 |
| Shared-header edit, forced full rebuild, changed archive | 0.461 | 2.797 | 2.555 |

Distx used **47% less time** than distcc on forced rebuilds with identical
output. It won all five pairs. With a changed header and output, its median
was **9% lower**, but it won only three pairs. Times ranged from 2.37 to
5.38 seconds for distx and 2.24 to 4.97 seconds for distcc in that case.
This sample does not establish a consistent advantage for changed builds.

## Where time went

- A new distx workspace uploaded about 1.12 MB of inputs. On the first
  measured clean distcc build, the 15 LZO-compressed preprocessed inputs
  totaled about 561 kB. These payload counts exclude protocol overhead.
- For a one-file edit, distcc returned a compressed object of about 1.3 kB
  and updated the archive locally. Distx retrieved the full 128,350-byte
  archive. Distx took **4.4 times as long** by median. One run took 6.25 seconds.
- With no edits, local Make could decide immediately that the build was
  current. Distx still scanned files, launched the remote helper over SSH,
  ran Make and checked the output. No artifact data crossed the network.
- To measure the cost of a download, we also removed only the local distx
  archive after a forced rebuild. With the worker already up to date,
  retrieving the missing archive took 1.140 seconds by median, versus
  0.193 seconds with a matching archive. These are separate runs using
  equal-sized archives. Download times ranged from 0.65 to 7.80 seconds.

## How to repeat the comparison

The client ran Gentoo Linux on ARM64. Both remote modes used the same OpenBSD
amd64 machine over its Tailscale address. GCC 16.2.1 targeted AArch64 Linux in
all modes. The native Gentoo and cross toolchains have different defaults.
The benchmark explicitly set `_FORTIFY_SOURCE=2` after a pilot exposed a
difference in the generated objects. Pilot runs are excluded.

Each trial started with a new directory containing the 15 top-level C files and
11 top-level headers from zlib 1.4, plus this GNU Makefile.

```makefile
objects = $(patsubst %.c,build/%.o,$(wildcard *.c))
build/libz.a: $(objects)
	$(AR) rcsD $@ $^
build/%.o: %.c | build
	$(CC) -O2 -fPIC -DHAVE_UNISTD_H -D_FORTIFY_SOURCE=2 -c $< -o $@
build:
	mkdir -p $@
```

The archive SHA-256 for the source tarball `zlib-1.4.tar.xz` was
`4f11c512053d7bab8d9e9b89bde3575add3e4c50a383b42ef6cb837035fc5a7c`.
The worker had the cross-compiler but lacked Linux libc headers. We staged
the 96 required headers from the client's `/usr/include` once, preserving
their paths under a temporary directory. This toolchain setup was outside
the timed builds. Set `headers` below to that absolute directory on the worker.
An installed cross sysroot can supply those headers instead.

```sh
# Local
make -j8 -s CC=aarch64-unknown-linux-gnu-cc AR=aarch64-unknown-linux-gnu-ar

# distcc 3.4, one remote worker with eight slots and LZO, no fallback
DISTCC_HOSTS="$worker_ip/8,lzo" DISTCC_FALLBACK=0 DISTCC_VERBOSE=1 DISTCC_LOG="$log" \
	make -j8 -s CC="distcc aarch64-unknown-linux-gnu-cc" AR=aarch64-unknown-linux-gnu-ar

# distx workspace, SSH connection reuse enabled, SSH compression off
cross=/usr/local/cross/bin/aarch64-unknown-linux-gnu-
distx run --verbose --host "$worker" --output build/libz.a gmake -j8 -s \
	CC="${cross}cc -isystem $headers" AR="${cross}ar"
```

Each timing starts before launching the command and stops when it exits with
the archive available locally. Five trials rotated which mode ran first.
Fresh workspaces had no build products. We left OS caches and SSH connection
reuse enabled. Distcc preprocessed and archived locally and logged remote
compilations. Distx ran Make and the archiver remotely. The benchmark covers
the workspace architecture, separate from distx's per-file C compiler wrapper.

Within each trial we ran a clean build, repeated it with no edits, appended a
comment to `zutil.c`, then replaced the original file's `"file error"` string
with `"file issue"`. Next we forced a rebuild with `-B`. For distx only, we then
deleted the local archive and repeated the command without `-B` to measure an
artifact download with a warm worker. In a final pass we changed
`ZLIB_VERSION` in `zlib.h` from `"1.4"` to `"1.4-bench"` and used `-B` for
every mode. This Makefile does not automatically track headers.

After every timed command we linked and ran zlib's `test/example.c` against
the resulting static archive locally. All 95 checks passed. Every paired
distcc and distx archive had the same SHA-256. The native toolchain produced
different bytes and passed the same tests.
