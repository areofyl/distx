# Rust and Go builds on an M1 and an M900

The M1 finished both projects faster locally in every paired run.
On this hardware, the main benefit of the M900 was moving compilation off the client.
After a version edit, the median download fell by 96.4% for ripgrep and 98.0% for shfmt compared with the first download.

## Results

The [raw measurements](languages.csv) contain 42 pairs and six additional checks with `--reuse-output`.
Times and file payloads are medians.
The last two columns count bytes for distx and exclude manifests, chunk signatures and SSH overhead.

| Project | Build | Local | distx | distx wins | Upload | Download |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| ripgrep | Fresh | 3.898 s | 46.445 s | 0/3 | 745,028 | 4,020,847 |
| ripgrep | Unchanged | 23.3 ms | 338.6 ms | 0/9 | 0 | 0 |
| ripgrep | Source edit | 646.1 ms | 2.408 s | 0/9 | 1,870 | 146,723 |
| ripgrep | Output reuse | — | 128.3 ms | — | 0 | 0 |
| shfmt | Fresh | 3.401 s | 16.671 s | 0/3 | 293,631 | 1,522,224 |
| shfmt | Unchanged | 31.8 ms | 220.6 ms | 0/9 | 0 | 0 |
| shfmt | Source edit | 139.1 ms | 585.8 ms | 0/9 | 6,445 | 30,842 |
| shfmt | Output reuse | — | 59.8 ms | — | 0 | 0 |

Fresh remote builds ranged from 41.15 s to 50.01 s for ripgrep and 14.53 s to 18.13 s for shfmt.
After a source edit, the remote ranges were 2.17 s to 3.74 s and 531.0 ms to 751.0 ms, respectively.
Three fresh pairs per project give limited evidence about run-to-run variation.

## Where time went

Cargo reported a median of 20.15 s for a fresh build on the M900, compared with 3.87 s on the M1.
The total remote time also includes scanning, workspace updates, file transfers and output verification.
The toolchains and targets differed, so these results cannot isolate the cost of distx itself.

An unchanged build with `--output` still launches the build tool and checks the result.
With `--reuse-output` the worker skipped the command in all six timed trials.
Use [output reuse](../docs/usage.md#reuse-a-connection) only when the command and synced inputs fully determine the result.

## How I measured

I compared a direct build on an eight-core Apple M1 running AArch64 Linux with a connected distx workspace on an eight-thread Intel i7-6700T M900 running OpenBSD 8.0.
The client ran distx from revision `9155227` with default workspace compression.
Both machines had native chunk matching enabled.
The client and worker used separate temporary home directories.
I established the session and started the Python workspace helper before timing.

Each project had three rounds with a new source directory on each side.
Each round started with a fresh build, followed by three pairs of unchanged builds and source edits.
I alternated which machine built first within each round and reversed the starting order in the second round.
I kept all measured times, including outliers.
A Go pilot exposed a delay from polling for process completion, so I discarded the pilot and used a blocking wait for both projects.

Wall time starts immediately before launching the command and ends when it exits with the executable on the client.
Dependency downloads, session setup and functional checks were outside the timed interval.
OS file caches stayed enabled.
For remote builds I ran the same build commands through `distx run --verbose --host builder --output PATH`, using the paths below.
Each round ended with a warm-up `--reuse-output` call followed by an identical timed call.
I checked for the worker's `command skipped` message on every timed reuse.
These six calls are separate from the paired builds.

### Rust

I built [ripgrep 14.1.1](https://github.com/BurntSushi/ripgrep/tree/4649aa9700619f94cf9c66876e9549d83420e16c) with Rust 1.99.0 on Linux and 1.98.1 on OpenBSD.
I staged the locked dependencies with `cargo vendor` outside the project, used a new target directory per round and set `CARGO_PROFILE_DEV_DEBUG=0` on both machines.

```sh
cargo build --offline --locked --bin rg -j8
```

I requested `target/debug/rg` and toggled a `-bench` suffix in `crates/core/flags/doc/version.rs`.
Each compiler targeted its own operating system and architecture.
I ran the version and search checks on each binary's native platform and compared the worker's SHA-256 digest with the downloaded file.
The OpenBSD binary cannot run directly on the Linux client.

### Go

I built [shfmt 3.11.0](https://github.com/mvdan/sh/tree/8a52daabb9b3c31255442161a2eb7a00b365c006) with Go 1.27.5 on Linux and Go 1.27.1 on OpenBSD.
Both sides used `GOOS=linux`, `GOARCH=arm64`, `CGO_ENABLED=0` and preloaded Go modules with network fetching disabled.
Each round used a separate empty `GOCACHE` on each machine, including for standard library compilation.

```sh
go build -p 8 -mod=readonly -trimpath -buildvcs=false -ldflags="-s -w" -o build/shfmt ./cmd/shfmt
```

I requested `build/shfmt` and toggled the version string between `(devel)` and `bench` in `cmd/shfmt/main.go`.
I ran every returned executable on the client, checked its version and verified the formatting of a shell conditional.
