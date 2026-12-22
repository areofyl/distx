# distx

Build a project on a second machine over SSH and get the binary back locally.

```sh
distx run --host builder cargo build --release
```

distx copies project inputs to a private workspace on the host, runs Cargo there,
and brings the binaries back under `target/release/`. The next build reuses the
remote workspace and uploads only changed inputs. This workflow requires no
distx installation on the host.

**Experimental.** Use a trusted SSH host. A workspace build runs on one machine.
For parallel C compilation across machines, see [Distribute C files](#distribute-c-files).

## Build the client

Use a C compiler, GNU Make, Python 3, Git, SSH and the BLAKE3 C library
(`blake3.h` and `libblake3`). The Makefile uses `pkg-config` if available.

```sh
git clone https://github.com/areofyl/distx.git
cd distx
make
./distx --version
```

## Try a two-machine build

Start in the distx checkout. Replace `builder` with an SSH host that has Python 3
and a C compiler. This demo uses a temporary directory containing just the sample
source. Use machines with compatible operating systems and architectures if you
want to run the binary locally.

```sh
host=builder
ssh "$host" 'python3 --version && command -v cc'
dx="$PWD/distx"
demo=$(mktemp -d)
cp test.c "$demo/"
cd "$demo"
"$dx" sync --dry-run .
time "$dx" run --verbose --host "$host" --output hello cc test.c -o hello
file hello
```

Run `./hello` on a compatible machine. It prints `Hello from distx!`.
Now repeat the build, then change the source and build again.

```sh
time "$dx" run --verbose --host "$host" --output hello cc test.c -o hello
printf '\n/* edited locally */\n' >> test.c
time "$dx" run --verbose --host "$host" --output hello cc test.c -o hello
```

Expect one file sent on the first build, zero on the second, and one after the edit.
Workspace uploads and downloads use zlib compression by default. Each block
travels uncompressed if compression would make it larger. Set
`DISTX_COMPRESS=0` to disable workspace compression. The separate per-file C
mode still uses `DISTX_COMPRESS=1` to opt into zstd.

The counters describe source uploads. With `--verbose`, look for
`Unchanged hello (download skipped)` on repeat builds. distx compares the
file size, executable flag and SHA-256 digest before skipping a download.
Cargo supplies the list of binaries after a build, so distx uses the previous
build's paths as candidates for comparison.

When an output changes, distx splits it into chunks based on their content.
Inserting bytes near the start can shift the rest of a file. The worker can
still find matching chunks and tell distx where to copy them from the local
file. It sends the remaining data with optional compression. Before replacing
the local copy, distx verifies the entire file against the worker's SHA-256
digest.

For small files most chunks are 1–8 KiB. The maximum chunk size grows with
the file up to 1 MiB. The client sends SHA-256 signatures for the first
8,192 chunks at most. Verbose transfer counts include chunk headers and the
output checksum. They exclude signatures, the manifest and SSH overhead.
For a small program, SSH and transfer time can easily exceed local compile time.

## Reuse a workspace worker

If the host also has a working `distx worker` in its PATH or at
`~/.local/bin/distx`, connect once before repeated builds.

```sh
distx connect builder
distx run --host builder --verbose cargo build
distx run --host builder --verbose cargo build
distx disconnect builder
```

The first workspace command opens a dedicated SSH channel and starts the Python
helper. Later builds reuse that process. Look for `Transport: persistent workspace
worker` in verbose output. The session also keeps the existing C worker for
`exec`, `ping` and per-file compilation. Disconnect and reconnect after updating
distx. Requests to the same session run one at a time.

Connected builds are noninteractive. Terminal stdin is empty and regular file
input is buffered on the worker. Pipes and sockets use the streaming one-shot
connection. A broken workspace connection is discarded without retrying the job.
Without a session, builds continue to work over one-shot SSH.

## Build your own project

Run from the project root with the compiler and dependencies installed on the
host. These examples assume the client binary is on your local `PATH`.

```sh
distx sync --dry-run .
distx run --host builder cargo build
distx run --host builder --output build/myapp make -j8
distx run --host builder --output hello go build -o hello hello.go
```

- `cargo build` returns binary and example executables reported by Cargo under
  `target/`. If you supply your own `--message-format` or use a custom output
  directory, specify the file with `--output`.
- `--output` enables sync and names one regular file relative to the project
  root. The build must produce that path. distx replaces the local file after
  successful execution and transfer. Symlinks and paths outside the workspace
  are rejected.
- Make, gmake, Ninja, Cargo build/check/test/run, and Go build/test sync
  automatically. Use `--sync` for other commands or `--no-sync` to skip sync.
  `--host localhost` runs the command directly.
- The compiler determines the target platform. For example, to produce a Linux
  ARM64 binary from a standalone Go file on a different host, run

```sh
distx run --host builder --output hello env CGO_ENABLED=0 GOOS=linux GOARCH=arm64 go build -o hello hello.go
```

Review the dry run before sharing a project. It includes untracked files. distx
skips Git-ignored files in Git repositories, symlinks, common build outputs and
some private paths such as `.env` and `.ssh`. Other sensitive files may still be
included. The host keeps sources and build outputs under `~/.distx/workspaces/`.
Deleting a synced input locally removes it from that workspace on the next sync.

## Distribute C files

For a Make project that honors `CC`, let Make schedule independent compilations
across compatible machines. Linking stays local.

```sh
DISTX_HOSTS="localhost/4 builder/8" make -j12 CC="distx run cc"
```

For a different target architecture, set `DISTX_REMOTE_CC` to a suitable
cross-compiler on the host. In this mode distx preprocesses C locally.

## Benchmark

[See how worker reuse and content-defined chunks affected repeated zlib builds](benchmarks/workers.md).

[Compare local Make, distcc and two earlier versions of distx on zlib](benchmarks/transfers.md).
The report includes clean builds, one-file edits, full rebuilds and file transfer
sizes. The [original benchmark](benchmarks/zlib.md) documents the build setup.

## Share a result

Try a real project and compare local and remote wall times for a clean build
and a one-file edit. [Open an issue](https://github.com/areofyl/distx/issues)
with the command, both machines' operating systems and architectures, the
network type, the timings, and the first setup step that was confusing.
Remove private paths and hostnames from logs before posting.
