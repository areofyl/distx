# Compression and block reuse on zlib 1.4

## Median wall time in seconds

The previous client (`352ab24`) already skipped identical outputs. The new
client (`5cbd881`) also compresses workspace files and reuses matching blocks
of changed outputs. Both clients ran in the same set of trials.

| Build | Local Make | distcc | Previous distx | New distx |
| --- | ---: | ---: | ---: | ---: |
| Fresh workspace | 0.475 | 2.677 | 4.915 | 3.831 |
| No changes | 0.0022 | 0.0027 | 0.194 | 0.206 |
| One comment edit | 0.046 | 0.213 | 0.315 | 0.361 |
| One source edit, new archive | 0.053 | 0.230 | 0.942 | 0.348 |
| Full rebuild, identical archive | 0.457 | 2.657 | 1.713 | 1.538 |
| Full rebuild, changed header and archive | 0.471 | 2.712 | 2.401 | 2.860 |

The new client used **63% less time** than the previous one for the source
edit, winning all five pairs. It cut fresh workspace time by 22% at the
median. Distcc still won four of five pairs for both cases. Local Make had
the lowest median in every case.

The new client beat distcc in all five full rebuilds with identical output,
using 42% less time at the median. Both distx clients already avoid the entire
download in this case, so this result reflects the benefit of the warm remote
workspace. When the shared header changed, the new client won three of five
pairs against distcc but had a 5.5% higher median. In that case its median
also rose 19% relative to the previous client. Five trials on a variable link
are too few to attribute every timing change to the transfer code.

## Distx file payloads in bytes

| Build | Previous upload | New upload | Previous download | New download | Reused locally |
| --- | ---: | ---: | ---: | ---: | ---: |
| Fresh workspace | 1,116,115 | 425,832 | 128,350 | 62,036 | 0 |
| One source edit, new archive | 7,485 | 2,780 | 128,350 | 4,972 | 114,688 |
| Full rebuild, changed header and archive | 104,887 | 35,749 | 128,390 | 64,391 | 0 |

The source edit changed one error string in `zutil.c`. Seven 16 KiB blocks
matched the previous archive. The client reused them and downloaded the
compressed remainder. Changing the version string in `zlib.h` changed the
archive layout enough that no blocks matched. Only compression helped with
that download. Both clients skipped unchanged archives entirely.

The new payload counts include block framing and the final output checksum.
They exclude the workspace manifest, block signatures, Python helper, SSH
and other protocol traffic. Previous payload sizes come from the uncompressed
files sent and retrieved. Distcc transfers different files and does not use
this protocol, so its payload columns are blank in the [raw data](transfers.csv).

## Method

We repeated the [zlib build procedure](zlib.md#how-to-repeat-the-comparison)
with the same client, worker, compiler options and eight jobs. Each of five
rounds rotated the starting mode across local Make, distcc 3.4 with LZO,
previous distx and new distx. Each mode started with a fresh project directory.
The six cases ran in table order. We omitted the missing-archive control from
the earlier experiment and moved the header edit into each round.

Wall time included starting the build and returning the archive. Both distx
versions used the same SSH settings with connection reuse enabled and SSH
compression disabled. Distcc fallback was disabled. The distcc logs recorded
235 successful remote compilations. All 120 archives passed the upstream
example program locally. Every corresponding archive from the three remote
build modes had the same SHA-256 digest.
