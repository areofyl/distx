# How distx runs a build

Each `distx run` invocation schedules one command on one host.
Where you put distx in the build determines whether that command builds a project or compiles a single file.

| Invocation | Where the build runs | What crosses the network |
| --- | --- | --- |
| `distx run --sync --host builder make -j8` | Make and its jobs run on `builder` | Project inputs, standard output and errors |
| `make -j8 CC="distx run --adapters cc"` | Make runs locally and schedules eligible C compilations through distx | One source file and one object per remote compilation |

The first approach works across languages because the project's build tool handles dependencies and parallelism on the worker.
The second can use several hosts in one build because Make starts a separate distx process for each compiler invocation.

## How a command gets a host

The [scheduler](../src/scheduler.c) decides whether a command needs a workspace, qualifies for single-file C compilation or can run directly.
With a host pool and the single-file C adapter enabled, linking and unsupported invocations of `cc`, `gcc` and `clang` stay local.

For other jobs, the scheduler uses an explicit host, a [configured pool](configuration.md#share-work-across-hosts) or the local machine.
Pool jobs reserve slots using file locks shared by distx processes on the client.
Each process tries the next host if its preferred host is busy and releases its slot when the command finishes.

Local commands run directly in the caller's directory.
A plain remote command such as `distx run --host builder hostname` goes through [SSH](../src/process.c) without copying project files.

## What happens during a workspace build

Consider `distx run --host builder --output build/hello make build/hello` in a project with a Makefile and a C source file.

1. The [scanner](../src/scan.c) lists eligible files, applies Git ignores and records each file's size and executable flag.
2. The [Python helper](../src/sync.py) excludes the requested output and sends a manifest or an update to a cached copy. Input hashes use BLAKE3 when available and SHA-256 otherwise.
3. The worker locks the workspace using an ID the client derives from its hostname and absolute project path.
4. It compares the manifest with its saved records and checks whether the files on disk have changed.
5. It stages missing or changed files before updating the tree and removes inputs that disappeared from the manifest.
6. It runs Make, forwards standard output and errors, and returns `build/hello` after success.

The worker keeps the tree under `~/.distx/workspaces/`, including generated files that Make can reuse.
If you edit only a header, distx uploads the changed header and Make decides which objects need rebuilding.
Two builds targeting the same workspace on the same worker take turns under the workspace lock.

## What can a repeated build skip?

| Work | When distx can skip it |
| --- | --- |
| Sending an input file | The manifest entry and the worker's file metadata still match the saved records |
| Sending the full manifest | A connected worker has the right previous version and can reuse it or apply an update |
| Downloading a file | The local copy matches the worker's output, including its executable flag |
| Running the command | A connected worker receives the same `--reuse-output` request twice in a row and verifies that the inputs and output still match |

The client still scans local inputs on each workspace build.
With `--output`, the command runs even when the download is skipped.
Use [`--reuse-output`](usage.md#reuse-a-connection) only when the synced inputs and command determine the result.
A toolchain change outside the project can leave those inputs unchanged.

### Returning a changed file

When a local copy exists, the client can send hashes of chunks whose boundaries depend on the file contents.
The worker sends references to matching chunks and data for the rest.
If it has a verified copy of the old file, it can also send compressed differences where they save space.

The client reconstructs the file in a temporary location, verifies its SHA-256 checksum and replaces the destination after success.
The optional [native chunk matcher](../src/chunks.c) accelerates the same boundary search used by Python.

## How single-file C compilation differs

With `distx run --adapters`, the [C adapter](../src/adapters/compiler.c) sends one source file to a temporary directory on the worker.
Setting `DISTX_REMOTE_CC` adds a local preprocessing step so the source includes the contents of local headers.
The worker compiles the file and sends the object back through standard output, with diagnostics on standard error.
The client installs the object after success and the worker removes its temporary directory.
The remote compiler must produce objects compatible with the local linker and target.

## What a connection keeps open

`distx connect builder` starts a [local session process](../src/session.c) that listens on a private Unix socket and starts [`distx worker`](../src/worker.c) over SSH.
The [worker protocol](../src/protocol.c) carries `ping`, `exec` and individual C compilation requests.

The first connected workspace build starts a separate Python helper and SSH channel for workspace requests.
The [Makefile](../Makefile) embeds the Python helper in the distx binary, so a one-off workspace build needs Python on both machines but no distx installation on the worker.
Workspace commands with a pipe or socket as standard input use a separate SSH invocation to stream that input.

Each persistent session handles one request at a time, regardless of the host's slot count.
Disconnecting closes the session and drops its in-memory caches, while the worker keeps the project tree for the next build.
