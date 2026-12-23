# Configuring distx

Set environment variables on the machine where you run distx.
Distx reads them each time you run a command and needs no configuration file.
Use a trusted SSH alias or `user@host` in place of `builder` in these examples.

| Variable | What it controls | Default when unset |
| --- | --- | --- |
| `DISTX_HOST` | One host for `distx run` | Use `DISTX_HOSTS` |
| `DISTX_HOSTS` | A pool of hosts and their job limits | Run locally |
| `DISTX_REMOTE_CC` | Compiler on the worker for individual C files | Send the source and use the requested compiler |
| `DISTX_COMPRESS` | Compression for files sent and received | On for workspaces, off for individual C files |

## Choose one worker

Set a variable before a command to apply it once.
Use `export` to keep it for the rest of the shell session.

```sh
DISTX_HOST=builder distx run --verbose hostname
export DISTX_HOST=builder
distx run --verbose hostname
distx run --host localhost hostname
```

`--host` overrides `DISTX_HOST`, which overrides `DISTX_HOSTS`.
Both `--host` and `DISTX_HOST` bypass pool limits.
To limit a single worker to four concurrent jobs, unset `DISTX_HOST` and set `DISTX_HOSTS=builder/4`.

## Share work across hosts

List hosts separated by spaces and give each an optional positive slot count.
A host without a count gets one slot.

```sh
unset DISTX_HOST
export DISTX_HOSTS="localhost/4 builder/8"
distx run --verbose hostname
```

With both hosts free, distx sends one job to `localhost` and two to `builder` per rotation.
The rotation continues across commands, so either host can get the first job of a new build.
If the preferred host is full, distx tries the next host.
If all slots are busy, the job waits.

A slot covers one scheduled command, including any subprocesses it starts.
For example, `distx run --sync make -j12` runs the entire build on one host and uses one slot.
To schedule [individual C compilations](usage.md#distribute-individual-c-compilations), run Make locally in a project that uses `CC`.

```sh
make -j12 CC="distx run --adapters --verbose cc"
```

## Choose a remote C compiler

With `distx run --adapters`, distx sends a single C source file without its local headers.
Setting `DISTX_REMOTE_CC` makes the local compiler preprocess the file before sending it.
The value must be a single executable name or path on the worker.

```sh
DISTX_REMOTE_CC=cc distx run --adapters --host builder cc -c main.c -o main.o
```

If you link locally, choose a worker compiler that produces objects compatible with your local target.
For example, an x86-64 worker building for AArch64 Linux might use `DISTX_REMOTE_CC=/usr/local/cross/bin/aarch64-unknown-linux-gnu-cc`.
The setting applies to all remote hosts in the pool.
For a whole workspace build, pass the compiler to the build tool instead.

```sh
distx sync --dry-run .
distx run --sync --host builder make CC=clang
```

## Set compression

| `DISTX_COMPRESS` | Workspace transfers | Individual C transfers |
| --- | --- | --- |
| Unset | zstd or zlib | Off |
| `0` | Off | Off |
| `1` | zstd or zlib | zstd |

For full workspace files, distx uses zstd when both Python installations support it and falls back to zlib.
For compressed C transfers, install `zstd` on both machines.
Use `--profile` to compare timings on the same input.

```sh
DISTX_COMPRESS=0 distx run --adapters --profile --host builder cc -c main.c -o main.o
DISTX_COMPRESS=1 distx run --adapters --profile --host builder cc -c main.c -o main.o
```

## Restore the defaults

```sh
unset DISTX_HOST DISTX_HOSTS DISTX_REMOTE_CC DISTX_COMPRESS
distx run --verbose hostname
```

The last command should report `[distx] Executing on localhost`.
If you added exports to your shell startup file, remove them there too.

## Runtime files

Distx stores slot locks and rotation counters in `$XDG_RUNTIME_DIR`, falling back to `$HOME` when the variable is unset or empty.
The client keeps [persistent connection](usage.md#reuse-a-connection) sockets in `~/.distx/`.
Workers keep synced projects and build outputs under `~/.distx/workspaces/` between runs.
