# Connected distx versus distcc on zlib 1.4

Distx won five of six pairs for each full rebuild on an existing workspace.
The median time fell by 26% with an identical archive and 33% after a
shared header changed. Distcc won every no-change build because Make could
check the project locally. Single-file edits were close.

| Build | distcc median | distx median | distx wins |
| --- | ---: | ---: | ---: |
| Fresh project | 2.338 s | 2.456 s | 4/6 |
| No changes | 2.44 ms | 92.48 ms | 0/6 |
| Comment edit | 212 ms | 210 ms | 4/6 |
| Source edit | 215 ms | 224 ms | 3/6 |
| Full rebuild, identical archive | 2.258 s | 1.663 s | 5/6 |
| Full rebuild, changed header | 2.647 s | 1.766 s | 5/6 |

The [raw measurements](paired.csv) show the variation across rounds.
For fresh projects distx won four pairs, while distcc had the lower median.
With six pairs, small differences are inconclusive.

## Median file payloads in bytes

| Build | distcc upload | distcc download | distx upload | distx download |
| --- | ---: | ---: | ---: | ---: |
| Fresh project | 560,902 | 81,087 | 425,832 | 62,036 |
| No changes | 0 | 0 | 0 | 0 |
| Comment edit | 37,585 | 1,262 | 2,784 | 0 |
| Source edit | 37,592 | 1,272 | 2,780 | 1,453 |
| Full rebuild, identical archive | 560,909 | 81,097 | 0 | 0 |
| Full rebuild, changed header | 560,965 | 81,099 | 35,749 | 18,783 |

## What the byte counts cover

Distcc's verbose logs give the sizes of the LZO-compressed preprocessed
sources (`DOTI`) and returned objects (`DOTO`). Distx reports the workspace
file uploads and archive downloads, including chunk framing and checksums.
These counts exclude other traffic such as commands, manifests, chunk
signatures and SSH overhead. Zero means no file payload moved.

## How I measured

I used the [zlib 1.4 Makefile and cross-toolchain](zlib.md#how-to-repeat-the-comparison)
with eight jobs on the same OpenBSD worker. Distcc 3.4 used eight remote
slots with LZO and local fallback disabled. Distx used the workspace client
from `ec025e8` with default compression. I connected once and started the
workspace helper with a separate command before timing. A fresh project
therefore still had a warm connection.

Each of six rounds ran both tools in alternating order, starting with
distcc in odd rounds. Each tool got a fresh project directory per round.
I ran the cases in table order, timing from command launch to a local
archive. The comment edit left the archive unchanged. The source edit
replaced `"file error"` with `"file issue"` in `zutil.c`. Both full rebuilds
used `-B`, with the second changing `ZLIB_VERSION` in `zlib.h` to `"1.4-bench"`.

All 72 archives passed zlib's example program locally outside the timing
window. SHA-256 digests matched across tools and rounds for every case.
The distcc logs confirmed all 282 expected remote compilations.
