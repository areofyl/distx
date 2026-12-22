# Git and zlib builds on one M900

The [raw results](recheck.csv) include every measured build, file payload,
output digest and verified distcc job count. Lower times are better.

## Git 2.56.1

| Build | distcc median | distx median | distx wins |
| --- | ---: | ---: | ---: |
| Fresh workspace | 123.37 s | 71.63 s | 2/2 |
| Forced rebuild | 127.51 s | 21.61 s | 2/2 |
| Version string edit | 794 ms | 2.381 s | 0/8 |
| No changes | 305 ms | 1.415 s | 0/6 |

Fresh builds took 74.56 s and 68.70 s with distx and 128.53 s and 118.20 s with distcc.
Forced rebuilds took 21.51 s and 21.70 s with distx and 128.30 s and 126.71 s with distcc.
The two rounds reversed the order of the tools. Treat these results as
observations on this setup. Two pairs give little information about outliers.

Both fresh pairs took about 42% less time with distx. Distcc moved
54.23 MB of compressed file data on both fresh and forced builds.
Distx moved 19.17 MB on a fresh workspace. On a forced rebuild it
recompiled on the worker, then skipped the identical executable.
No file payload moved. Control traffic still crossed the network.

Distcc won all eight edits. Its slowest edit (1.88 s) still finished
sooner than the fastest distx edit (2.16 s). Distx reduced median file
payload from 74.5 kB to 40.1 kB per edit, but its unchanged build alone
took longer than a typical distcc edit.

## zlib 1.4

| Build | distcc median | distx median | distx wins |
| --- | ---: | ---: | ---: |
| Fresh workspace | 2.888 s | 3.779 s | 2/6 |
| First unchanged build | 3.04 ms | 43.11 ms | 0/6 |
| Second unchanged build | 2.93 ms | 34.68 ms | 0/6 |
| Comment edit | 217 ms | 162 ms | 6/6 |
| Source edit | 217 ms | 187 ms | 4/6 |
| Forced rebuild | 3.892 s | 1.412 s | 6/6 |
| Changed header and forced rebuild | 2.528 s | 1.663 s | 5/6 |

Forced rebuilds took 1.27–1.62 s with distx and 1.95–5.60 s with distcc.
A changed header moved 41,762 file bytes with distx and 642,064 with
distcc. On source edits, two distx runs and one distcc run took over a
second despite medians close to 200 ms.

### With debug information

| Build | distcc median | distx median | distx wins |
| --- | ---: | ---: | ---: |
| Fresh workspace | 15.75 s | 20.90 s | 0/1 |
| First unchanged build | 2.73 ms | 70.96 ms | 0/8 |
| Second unchanged build | 2.39 ms | 52.32 ms | 0/8 |
| Source edit | 1.475 s | 334 ms | 8/8 |

The fresh debug build was timed once per tool. Repeated source edits
took 0.305–1.375 s with distx and 0.56–5.08 s with distcc.

## How we measured

We compared distx `e51192c` and distcc 3.4 with eight jobs on one OpenBSD
amd64 M900 over Tailscale. The client ran Linux on AArch64. Both used
the worker's AArch64 Linux cross compiler for C compilation. Distcc used
eight remote slots, LZO and no local fallback. Make, preprocessing and
linking or archiving ran locally with distcc. Connected distx ran the
build on the worker with compression and the optional C chunk library
enabled at both ends. We established the SSH session and started the
workspace helper before timing.

Wall time runs from command launch until the output is available on
the client. Fresh builds used new workspaces. OS caches stayed enabled.
We kept slow runs and ran the two tools sequentially. File bytes count
distcc's compressed preprocessed input and object records, or distx's
workspace uploads and artifact downloads. They exclude control traffic,
manifests, signature metadata and transport overhead.

### zlib 1.4

We used the [zlib Makefile](zlib.md#how-to-repeat-the-comparison) with
`-O2 -fPIC -DHAVE_UNISTD_H -D_FORTIFY_SOURCE=2`. Six rounds alternated
which tool went first. Each round started fresh, repeated without edits
twice, appended a comment to `zutil.c`, then replaced the original file's
`"file error"` with `"file issue"`. The last two commands used `-B`, first
with no further edits, then with a change to `ZLIB_VERSION` in `zlib.h`.
The Makefile does not track header dependencies.

A separate `-g3` run started with one fresh build per tool. Eight rounds
then repeated two unchanged builds and toggled the same source edit.
All 134 archives passed the upstream example outside the timing window.
Standard archives were identical for each pair. Debug archives differed
but matched after stripping debug information.

### Git 2.56.1

We built the `git` target with `-O0 -g0 -fPIE -fstack-protector-strong
-D_FORTIFY_SOURCE=0`, Linux AArch64 platform settings and header
dependency tracking. We disabled gettext, curl, Rust, Tcl/Tk, Perl and
OpenSSL. One priming build per tool followed the fresh builds
to populate the local output fingerprints and remote signatures. We
alternated tool order for six unchanged pairs and eight edits toggling
the `-bench` suffix in `version.c`. We forced recompilation with `-B`.

The second round used two more fresh directories and reversed the
fresh and forced build order. Only the first round included incremental
edits. Priming runs are excluded from the CSV and medians. In the CSV,
`cold` starts fresh, `force` uses `-B`, `noop` is unchanged Git and
`edit` changes one source file. For zlib, `unchanged` and `warm` are
the first and second repeats, `same` is a comment edit and `header`
is a forced rebuild with a changed header.

The Git executables differed between tools. We checked the version,
architecture and Makefile hash for each build. We also checked the version
suffix after each edit. After each round, each executable read a commit
made by the other, passed `git fsck --full` and reported a clean worktree.
The checks do not establish full functional equivalence.

The Git logs confirmed 1,748 remote C compilations per tool, including
435 for each fresh or forced build and one for each edit. Distcc logged
another 305 remote compilations across both zlib configurations.
