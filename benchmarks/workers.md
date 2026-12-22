# Repeated zlib builds with a persistent worker

A connected worker finished first in 15 of 18 pairs. Both modes used distx
`ec025e8` with content-defined chunking on an existing zlib 1.4 workspace.
The [raw timings](workers.csv) include every measured run.

| Build | One-shot median | Connected median | Connected wins |
| --- | ---: | ---: | ---: |
| No changes | 214 ms | 81 ms | 8/9 |
| One source edit | 371 ms | 272 ms | 5/6 |
| Shared header edit, full rebuild | 2.856 s | 1.473 s | 2/3 |

These are warm build times. Connecting took 465 ms and the first workspace
command took another 172 ms, including starting the Python helper. A connected
no-change build still took 1.12 s once. The three header pairs are too few
to predict a reliable speedup. Distcc timings in the [earlier comparison](transfers.md)
come from a separate run.

## Archive transfer

| Edit | Fixed blocks, downloaded | Content-defined chunks, downloaded | Reused locally with chunks |
| --- | ---: | ---: | ---: |
| Source | 4,972 B | 1,453 B | 125,482 of 128,350 B |
| Shared header | 64,391 B | 18,783 B | 88,272 of 128,390 B |

The [fixed-block client](transfers.csv) reused zero bytes after the header
edit shifted parts of the archive. The new client located matching chunks at
different offsets. Both transport modes transferred the same bytes for the
same edit. Counts cover the forward edit's compressed archive payload,
framing and checksum. They exclude uploads, signatures, manifests and SSH
traffic. The reverse edits have slightly different sizes.

## Procedure

Use the [eight-job cross-build](zlib.md#how-to-repeat-the-comparison) with
the archive already present on both sides. Connect and run a warm-up build.
Use separate local session directories for the connected and one-shot clients
while keeping the same source path and remote workspace. Alternate which
mode runs first in each pair. Time from client launch through local archive
availability.

For the source edit, toggle `"file error"` and `"file issue"` in `zutil.c`
on successive runs. Leave the edited string in place for the header test.
Add `zlib.h` as a prerequisite of every object and build once before timing.
Toggle `ZLIB_VERSION` between `"1.4"` and `"1.4-bench"` on successive runs.
Each pair applies the edit and then reverses it. All 36 archive SHA-256
digests matched the corresponding distcc outputs from the earlier comparison.
