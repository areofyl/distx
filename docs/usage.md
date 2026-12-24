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
distx run --sync --verbose --profile --host builder make -j8
```

The first two commands print a hostname without uploading files.
The third uses `--sync` to send the project and run the entire Make build on one worker.
Use `distx build` to sync the project and [bring back build products](#bring-a-file-back).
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

The preview lists relative paths and BLAKE3 or SHA-256 hashes locally.
It skips Git-ignored files in a repository and private paths such as `.git` and `.env`.
A relative symlink is preserved when its target is a regular file in the same sync. The preview lists the link as an input and hashes its target text.
Absolute links, links through other symlinks, and links to directories, missing files or excluded targets are skipped. The preview prints the skipped path and target to stderr.
Generic mode can include generated files in `build` and `target`.
Use `--tracked` for tracked files only or `--exclude build` to omit that directory.
Apply the same filters to the preview and the build.
Untracked files can still be included, so check the list for private files.

Remote workspace builds require Python 3 on both machines and the project's build tools on the worker.
The worker keeps build products between runs, and distx sends only changed inputs on subsequent builds.

By default, `distx run` treats every tool name the same.
Use `--sync` for any command that needs the project files.

```sh
distx run --host builder --sync sh build.sh
distx run --host builder --sync cargo test
```

With the optional `--adapters` flag, `distx run` recognizes a few build tools.
Preview the tool-specific exclusions with `distx sync --dry-run --adapters .`.

| Command | When `distx run --adapters` syncs automatically |
| --- | --- |
| `make`, `gmake`, `ninja` | Any invocation |
| `cargo` | `build`, `check`, `test` or `run` as the first argument |
| `go` | `build` or `test` as the first argument |

Use `--no-sync` to run directly even with adapters enabled.

## Bring a file back

By default, `distx build` looks for new or changed executable files on the worker.
Use `--report-only` to see what changed without downloading anything.
Use `--output` to select a specific file, including a non-executable file such as a library.
Repeat `--output` to request multiple files.
This example assumes your Makefile has a `build/hello` target.

```sh
distx build --host builder --output build/hello make build/hello
```

Choose a path inside the project without symlinks or `..` components.
The binary targets the worker's platform unless you cross-compile.
For a build that leaves all products on the worker, use `distx run --sync`.

To collect the binaries and examples Cargo reports under `target/`, enable the Cargo adapter.

```sh
distx build --adapters --host builder cargo build --release
```

Specifying `--output` or Cargo's `--message-format` disables Cargo report parsing.
With `distx run`, both `--output` and [`--reuse-output`](#reuse-a-connection) imply sync.

## Distribute individual C compilations

For a project whose Makefile uses `CC`, run Make locally and let distx schedule each eligible C compilation separately.

```sh
DISTX_HOSTS="localhost/4 builder/8" make -j12 CC="distx run --adapters cc"
```

The single-file path recognizes `cc`, `gcc` and `clang` with one C source, `-c` and a separate `-o` argument.
By default, it sends just the source file and returns the object file.
With a host pool, linking and dependency generation with flags such as `-MMD` stay local.
Setting `--host` or `DISTX_HOST` explicitly overrides this preference for `distx run --adapters`.

```sh
distx run --adapters --host builder cc -c main.c -o main.o
DISTX_REMOTE_CC=cc distx run --adapters --host builder cc -c main.c -o main.o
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
