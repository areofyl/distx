# distx

[![CI](https://github.com/areofyl/distx/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/areofyl/distx/actions/workflows/ci.yml)

distx is a language-agnostic build tool. It runs your existing build command on another machine over SSH and brings the results back.

- **Languages.** Build a single-language project or mix several languages in one build. distx passes files and commands to the worker without parsing your source code.
- **Machines.** The client, worker and target can have different CPUs and operating systems. I've used an x86-64 OpenBSD worker to cross-compile for an ARM64 Linux laptop.
- **Build systems.** Keep your existing Makefile, Cargo project or custom scripts. A workspace build needs no distx configuration file, compiler wrapper or language plugin.

## Requirements

| Machine | What you need |
| --- | --- |
| Client | Git, GNU Make and a C compiler to build distx, plus Python 3 and an SSH client |
| Worker | An SSH server, Python 3 and your project's build tools and dependencies |

The worker's toolchain determines which platforms can run the result.
Install distx on the worker only if you want [persistent connections](docs/usage.md#reuse-a-connection).

## Install

Run these commands on the client. On OpenBSD, use `gmake` in place of `make`.

```sh
git clone https://github.com/areofyl/distx.git
cd distx
make install
export PATH="$HOME/.local/bin:$PATH"
distx --version
```

## Build on another machine

Replace `builder` with a trusted SSH host. From your project's root, preview the files distx will send.
Check for private files, including untracked ones. distx preserves relative symlinks to regular files included in the sync. The preview warns about skipped links. Git-ignored files stay out of the workspace.

```sh
distx sync --dry-run .
```

**Make** can build the [quickstart](docs/quickstart.md) example on the worker. The executable comes back to `build/hello` locally.

```sh
distx build --host builder --output build/hello make -j8 build/hello
```

**Your own script** works the same way. If `build.sh` produces `out/app`, name that file as the output.

```sh
distx build --host builder --output out/app sh build.sh
```

**Cargo** can run a Rust project's tests and leave the build products on the worker.

```sh
distx run --host builder --sync cargo test
```

## How it works

distx keeps a workspace for each project on the worker. It sends missing or changed inputs and leaves intermediate files in place between builds.
If you edit a header, distx sends the header and your build tool decides what to rebuild.
After a successful build, distx skips downloading an output if your local copy already matches.

In a typical distcc build, Make runs locally and sends individual compilations to workers.
A distx workspace build runs the entire command on one worker, including any code generation, compilation and linking.
For C projects, an optional [compiler adapter](docs/usage.md#distribute-individual-c-compilations) can spread individual compilations across several machines.

## Performance

I built Git 2.56.1 and Linux 7.3 for ARM64 Linux with eight jobs on one x86-64 OpenBSD worker.
distx was faster on the full builds shown below. distcc was faster after small edits and when nothing changed.

| Project | Build | distx | distcc |
| --- | --- | ---: | ---: |
| Git | Fresh workspace | **71.63 s** | 123.37 s |
| Git | Forced rebuild | **21.61 s** | 127.51 s |
| Git | Version string edit | 2.381 s | **794 ms** |
| Git | No changes | 1.415 s | **305 ms** |
| Linux | Clean build, sources synced | **115.06 s** | 183.97 s |
| Linux | Version string edit | 5.68 s | **2.84 s** |
| Linux | No changes | 4.55 s | **0.97 s** |

Both projects used an established SSH connection for distx. [Git timings](docs/benchmarks.md) are medians from two to eight runs per case at `e51192c`.

Linux timings show one run per case with ARM64 `tinyconfig`. distx at `2ddeafd` used a list of 4,551 files from a prior build plus manual additions.
The clean build excludes configuration and initial sync. Sending the selected files took 14.71 s. An earlier full-tree sync took 323.42 s.
The kernel image distx returned matched the one I built directly on the worker byte for byte. However, I didn't boot the kernel.

## Alpha testing

I'm looking for testers, especially people using less common languages, mixed-language projects or different operating systems and CPUs on each end.
Use projects and machines you trust. [Tell me what worked or broke](https://github.com/areofyl/distx/issues) and include your build command, toolchain, and the OS and CPU of each machine.

## Documentation

- [Install distx](docs/installation.md) and [try your first remote build](docs/quickstart.md).
- Look up [commands and options](docs/usage.md) or [configure your workers](docs/configuration.md).
- See [how distx works](docs/architecture.md) and [how I measured performance](docs/benchmarks.md).
- If a build fails, start with the [troubleshooting guide](docs/troubleshooting.md).

## License

[BSD 2-Clause](LICENSE)
