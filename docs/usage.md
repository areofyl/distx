# Using distx

Follow the [installation guide](installation.md) to put distx on your PATH.
Replace `builder` with a trusted SSH host.
Run build commands from your project root.
For a complete example using the included C program, follow the [quickstart](quickstart.md).

## Run a command

Put distx options before the command and the command's own arguments after it.
Before running a remote build, check the file list from `distx sync --dry-run .`.

```sh
distx run --host localhost hostname
distx run --host builder hostname
distx run --verbose --profile --host builder make -j8
```

The first two commands print a hostname without uploading files.
The third syncs the project and runs the entire Make build on one worker.
Use `--verbose` to see the selected host and transfer details, and `--profile` for stage timings.
Both write to standard error.

## Choose a host

`distx run` checks these settings in order and uses the first one available.

1. `--host builder` selects a host for one command.
2. `DISTX_HOST` sets a default host.
3. `DISTX_HOSTS` lets distx choose an available slot from a space-separated list.
4. With none set, the command runs on `localhost`.

```sh
DISTX_HOST=builder distx run hostname
DISTX_HOSTS="localhost/4 builder/8" distx run --verbose hostname
```

In this pool, distx can schedule up to four jobs locally and eight on `builder`.
When both hosts are free, it assigns twice as many jobs to `builder` over a full rotation.
A host without a count gets one slot.
If all slots are busy, distx waits.
Unset `DISTX_HOST` before using a pool.

## Sync a project

Preview the files before sending a project to a worker.

```sh
distx sync --dry-run .
```

The preview lists BLAKE3 hashes and relative paths locally.
It skips symlinks, Git-ignored files in a repository, and directories such as `.git`, `build` and `target`.
Untracked files can still be included, so check the list for private files.

Remote workspace builds require Python 3 on both machines and the project's build tools on the worker.
The worker keeps build products between runs, and distx sends only changed inputs on subsequent builds.

| Command | When distx syncs automatically |
| --- | --- |
| `make`, `gmake`, `ninja` | Any invocation |
| `cargo` | `build`, `check`, `test` or `run` as the first argument |
| `go` | `build` or `test` as the first argument |

Use `--sync` for other commands, including shell scripts that need project files.
Use `--no-sync` to skip workspace sync for a recognized build command.

```sh
distx run --host builder --sync sh build.sh
distx run --host builder --no-sync make --version
```

## Bring a file back

Use `--output` to sync the project and copy one file back to the same relative path after a successful build.
This example assumes your Makefile has a `build/hello` target.

```sh
distx run --host builder --output build/hello make build/hello
```

Choose a path inside the project without symlinks or `..` components.
The binary targets the worker's platform unless you cross-compile.
Without an output option, Make leaves its files on the worker.

By default, `cargo build` returns binaries and examples that Cargo reports under `target/`.

```sh
distx run --host builder cargo build --release
```

Specifying `--output`, `--reuse-output` or Cargo's `--message-format` disables automatic collection.
Both output options imply sync and cannot be combined with each other or with `--no-sync`.

## Distribute individual C compilations

For a project whose Makefile uses `CC`, run Make locally and let distx schedule each eligible C compilation separately.

```sh
DISTX_HOSTS="localhost/4 builder/8" make -j12 CC="distx run cc"
```

The single-file path recognizes `cc`, `gcc` and `clang` with one C source, `-c` and a separate `-o` argument.
By default, it sends just the source file and returns the object file.
Compiler invocations such as linking and dependency generation with `-MMD` stay local in this mode, even with `--host`.

```sh
distx run --host builder cc -c main.c -o main.o
DISTX_REMOTE_CC=cc distx run --host builder cc -c main.c -o main.o
```

The second command preprocesses locally so the worker receives the contents of local headers.
Set `DISTX_REMOTE_CC` to the worker's cross-compiler path if it needs to produce objects for a different target.

Workspace transfers use compression by default.
Set `DISTX_COMPRESS=0` to disable it or `DISTX_COMPRESS=1` to also compress single-file C transfers with zstd installed on both machines.

## Reuse a connection

Install distx on the worker for `connect`, `exec` and `ping`.
A persistent connection serves workspace builds, individual C compilations, `exec` and `ping` for the same host.

```sh
distx connect builder
distx ping builder -c 3
printf 'hello\n' | distx exec builder wc -c
distx run --host builder --verbose --reuse-output build/hello make build/hello
distx run --host builder --verbose --reuse-output build/hello make build/hello
distx disconnect builder
```

`ping` measures one round trip by default.
Without a connection, `ping` and `exec` start a temporary worker and the first ping includes startup time.
`exec` runs a command without syncing files and accepts piped or redirected input.
`disconnect` closes the session after the current command finishes.

**Use `--reuse-output` only for deterministic builds.**
A connected worker can skip the immediately repeated command when its arguments, synced inputs and output still match.
When distx prints `(command skipped)`, the command has no side effects and distx does not replay its output or errors.
Use `--output` when the toolchain or external dependencies can change, or when the command must run every time.

## Other commands

Run `distx --help` for the command summary and `distx --version` for the installed version.
Distx starts `distx worker` automatically over SSH to handle protocol requests on standard input.
