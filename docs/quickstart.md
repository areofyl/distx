# Your first remote build

Compile and run the included `test.c` on a trusted SSH host, then bring the executable back to your machine.
Run the commands in order in the same local shell.

## Build distx

You'll need Git, GNU Make, a C compiler, Python 3 and an SSH client.
See [installation](installation.md) for package commands and optional features.
The remote host needs `python3` and `cc` on its PATH, plus `make` for the Makefile example.
Only the optional persistent connection requires distx on the worker.

If you already have a checkout, open it and skip the clone step.

```sh
git clone https://github.com/areofyl/distx.git
cd distx
```

```sh
make
./distx --version
```

## Check the worker

Replace `builder` with your SSH alias or `user@host`.
Check that SSH prints the worker's hostname and the paths to the tools.

```sh
worker=builder
ssh "$worker" 'hostname && command -v python3 && command -v cc && command -v make'
```

## Compile and run

`distx build` syncs the current directory to the worker before running your command.
Use a temporary directory so the worker receives only the example source.
Check that the preview lists just a hash and `test.c`.

```sh
distx="$PWD/distx"
demo=$(mktemp -d) && cp tests/test.c "$demo/" && cd "$demo"
"$distx" sync --dry-run .
```

Run the compiler and the new program on the worker in one command.

```sh
"$distx" build --verbose --host "$worker" --output hello sh -ec 'cc test.c -o hello; ./hello'
ls -l hello
```

You should see `Hello from distx!` from the worker.
After the command succeeds, `--output hello` copies the executable to `$demo/hello` locally.
The executable targets the worker's platform, so it may not run on yours.

## Build a Makefile project

Stay in the demo directory and add a Makefile that builds `build/hello`.
The worker needs `make` for this step.
Keep the tab at the start of each recipe line.

```sh
cat > "$demo/Makefile" <<'EOF'
build/hello: test.c
	mkdir -p build
	$(CC) test.c -o build/hello
EOF

"$distx" build --verbose --host "$worker" --output build/hello make build/hello
ls -l build/hello
```

The argument after `make` selects the target, and `--output` names the file to bring back.
For your own project, run `"$distx" sync --dry-run .` from its root to review the files before sending them.
Then replace `make build/hello` with your build command and `--output build/hello` with the output path relative to the project root.
For a command that needs no project files, use `distx run` as shown in the [usage guide](usage.md#run-a-command).

## Reuse a connection (optional)

For repeated builds, `connect` keeps an SSH session and a workspace worker available between commands.
The worker needs a distx binary built for its platform on its PATH or at `~/.local/bin/distx`.

From the demo directory, connect once, run as many builds as you need, then disconnect.

```sh
"$distx" connect "$worker"
"$distx" build --verbose --host "$worker" --output build/hello make build/hello
"$distx" disconnect "$worker"
```

Look for `Transport: persistent workspace worker` in the verbose output to confirm the build used the connection.
