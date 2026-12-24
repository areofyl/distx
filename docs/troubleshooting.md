# Troubleshooting distx

Replace `builder` with a trusted SSH host.
The examples assume [distx is on your PATH](installation.md#install-for-your-account) and use `test.c` and the Makefile from the [quickstart](quickstart.md#build-a-makefile-project).

## SSH fails or the worker does not respond

Start with two commands that send no project files.

```sh
ssh builder hostname
distx run --verbose --host builder hostname
```

Both should print the worker's hostname.
If SSH fails, check the host alias, username and authentication with `ssh -v builder hostname`.
If both succeed but distx reports `no workspace response`, check Python on both machines.

```sh
python3 --version
ssh builder 'python3 --version'
```

Workspace builds start Python over SSH.
Check that the worker's shell startup files stay quiet for noninteractive commands, since extra output can interfere with the protocol.

## The worker reports `gcc: not found`

Check which tools the worker can find in a noninteractive shell.

```sh
ssh builder 'command -v cc && command -v make'
```

If the worker provides `cc`, use it in place of `gcc`.
For a workspace build, pass `CC=cc` to Make.
For single-file compilation, check that [`DISTX_REMOTE_CC`](configuration.md#choose-a-remote-c-compiler) names an executable on the worker.

## A command unexpectedly runs locally

Check the host settings in the shell that starts the build.

```sh
printf 'DISTX_HOST=%s\nDISTX_HOSTS=%s\n' "$DISTX_HOST" "$DISTX_HOSTS"
distx run --adapters --verbose --host builder cc -c test.c -o test.o
```

The compile should report `Executing on builder`.
If a [host pool](configuration.md#share-work-across-hosts) seems to have no effect, unset `DISTX_HOST` and remove any explicit `--host` option.

When choosing from a pool, the C adapter keeps linking, preprocessing and dependency generation with flags such as `-MMD` local.
To run the whole build remotely, use a [workspace build](usage.md#sync-a-project).

## The linker reports `file in wrong format`

Check the object and the default targets of both compilers.

```sh
file test.o
cc -dumpmachine
ssh builder 'cc -dumpmachine'
```

You can also check the worker with `distx run --host builder cc -dumpmachine`.
Name the host explicitly because the C adapter keeps compiler probes local when using a pool.
An x86-64 object cannot be linked into an AArch64 executable.
Select a [remote cross-compiler](configuration.md#choose-a-remote-c-compiler) for the local target and rebuild the incompatible objects.

## A header or project file is missing

**Single-file C compilation** sends only the source by default.
If the header is available locally, preprocess on the client before sending the source.

```sh
DISTX_REMOTE_CC=cc distx run --adapters --host builder cc -c test.c -o test.o
```

Replace `cc` after the equals sign with the worker's cross-compiler path if needed.

**Workspace builds** send files from the directory where you run distx.
Preview the upload from the project root.

```sh
distx sync --dry-run .
```

If a file is absent, check the Git ignores and input filters. For a symlink, check the preview warnings and make sure both the link and its regular-file target are selected. Use a relative target that stays inside the project and resolves without passing through another symlink.
With `--adapters`, preview the extra exclusions for generated files using `distx sync --dry-run --adapters .`.
Use `git check-ignore -v -- path/to/file` in a Git checkout to find the matching rule.
Generate missing build products on the worker.
For scripts that need the project tree, add `--sync` before the command.

## The build succeeds but the output is missing

Use `distx run --sync` to leave outputs on the worker or `distx build` to collect executables.
After reviewing the sync preview, request the file explicitly.

```sh
distx run --host builder --output build/hello make build/hello
```

For `missing or unsafe output`, check that the build creates a regular file at that exact project-relative path.
Avoid absolute paths, `..` components and symlinks.
If `--reuse-output` skips a command you need to run, switch to `--output`.

## A persistent connection fails

If you see `Could not start session`, verify that the worker can run distx.

```sh
distx --version
ssh builder 'if command -v distx >/dev/null; then distx --version; else "$HOME/.local/bin/distx" --version; fi'
```

[Install the same revision](installation.md#set-up-a-worker) on both machines.
If a session is already open, close it with `distx disconnect builder` after updating.
Then start a new session and check for three `PONG` replies.

```sh
distx connect builder
distx ping builder -c 3
```

For `session path: Permission denied`, check that the local `~/.distx` directory belongs to your user and has mode `0700`.
Use the same SSH alias for `connect` and `run`.

## Compression fails

If `DISTX_COMPRESS=1` produces a `zstd` error, check both machines.

```sh
command -v zstd
ssh builder 'command -v zstd'
```

Install zstd on the side where it is missing or unset `DISTX_COMPRESS` to disable compression for individual C files.
Full workspace files use Python’s zstd support when available on both machines and zlib otherwise.
Set [`DISTX_COMPRESS=0`](configuration.md#set-compression) to test without compression in either mode.

## The remote build is slow

Profile the same build twice to compare the first run with an unchanged build.

```sh
distx run --verbose --profile --host builder --output build/hello make build/hello
```

| Where time goes | What to check |
| --- | --- |
| Scheduling | Check whether all slots in the pool are busy. |
| Local workspace scan | Review the dry run for unrelated files and run from the project root. |
| Workspace sync | Compare the uploaded bytes and changed file count across runs. |
| Remote command | Check whether Make recompiles files on an unchanged build. |
| Output retrieval | Look for `download skipped` or the number of bytes reused locally. |

Some timings overlap, so use `Total` for the overall comparison.
Small builds can finish faster locally even when the worker sends no file data.
See [benchmarking distx](benchmarks.md#measure-a-workspace-build) for a repeatable comparison.
