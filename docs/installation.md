# Installing distx

Build distx on the machine where you run your commands.
For a one-off workspace build, the worker only needs an SSH server, Python 3 and the tools your project uses.
For persistent connections, build and install distx on the worker too.

## Install build dependencies

You need Git, a C compiler, GNU Make, Python 3, an SSH client and the BLAKE3 C library.
Use Python 3.9 or later for [file descriptor passing](https://docs.python.org/3/library/socket.html#socket.recv_fds) in connected workspaces.
The package lists below include the zlib headers for [optional native chunk matching](#optional-native-chunk-matching).
Run the package commands for your system as root, then return to your regular account.

### Gentoo

The C library comes from [dev-libs/blake3](https://packages.gentoo.org/packages/dev-libs/blake3).

```sh
emerge --ask dev-vcs/git sys-devel/gcc dev-build/make dev-lang/python \
	net-misc/openssh virtual/pkgconfig dev-libs/blake3 sys-libs/zlib
```

### Debian and Ubuntu

```sh
apt update
apt install git build-essential python3 openssh-client pkg-config zlib1g-dev
apt-cache policy libblake3-dev
```

If APT lists a candidate version, install the development package.
It is available in [Debian Forky](https://packages.debian.org/forky/libblake3-dev) and [Ubuntu 26.04 Universe](https://packages.ubuntu.com/resolute/libblake3-dev).

```sh
apt install libblake3-dev
```

If there is no candidate, use the [source fallback](#build-without-a-system-blake3-package) after cloning distx.

### Arch Linux

The [libblake3 package](https://archlinux.org/packages/extra/x86_64/libblake3/files/) includes the headers.

```sh
pacman -S --needed base-devel git python openssh libblake3 zlib
```

### OpenBSD

Make sure the OpenBSD compiler set is installed, then use [pkg_add](https://man.openbsd.org/pkg_add) for the remaining dependencies.
Select Python 3 if prompted.

```sh
pkg_add git gmake python blake3
```

Use `gmake` in place of `make` in every distx build command below.

## Build distx

Run these commands as the user who will run distx.

```sh
git clone https://github.com/areofyl/distx.git
cd distx
```

If you installed the BLAKE3 development files, build with GNU Make.
Otherwise, follow the [source fallback](#build-without-a-system-blake3-package) instead.

```sh
make
```

## Install for your account

From the repository root, install the executable and check that it runs.

```sh
mkdir -p "$HOME/.local/bin"
install -m 755 distx "$HOME/.local/bin/distx"
export PATH="$HOME/.local/bin:$PATH"
distx --version
distx sync --dry-run .
```

The dry run prints file hashes and paths without contacting a worker.
Add the `export` line to your shell startup file to keep `distx` on your PATH in new terminals.

## Set up a worker

Choose a trusted SSH host and install your project's compiler and build tools there.
Replace `builder` with your SSH alias or `user@host`.
For the [C quickstart](quickstart.md), check the worker from your local shell.

```sh
worker=builder
ssh "$worker" 'hostname && command -v python3 && command -v cc && command -v make'
```

For persistent connections, repeat the [build](#build-distx) and [installation](#install-for-your-account) steps on the worker using the same distx revision.
Build for the worker's own operating system and CPU, even if you cross-compile your project.
The SSH session looks for `distx` on the worker's PATH, then at `~/.local/bin/distx`.

Verify the persistent connection from your local shell.

```sh
distx connect "$worker"
distx ping "$worker" -c 3
distx disconnect "$worker"
```

Expect three `PONG` replies.
Follow the [quickstart](quickstart.md) to compile a program and retrieve it.

## Optional native chunk matching

The optional C library speeds up matching parts of a new build output against an older copy.
It requires a C compiler, zlib headers and Python's `ctypes` module.
Run these commands from the distx checkout on either machine or both.

```sh
make test-chunks
make install-chunks
```

This installs `~/.local/lib/distx/chunks.so` for the current user.
Reconnect any active sessions to load it.
Machines without the library use the Python implementation.

## Build without a system BLAKE3 package

From the distx checkout, compile the [portable BLAKE3 C sources](https://github.com/BLAKE3-team/BLAKE3/blob/1.8.5/c/README.md) directly into distx.
Clone the dependency once, then repeat the remaining commands whenever you rebuild distx.

```sh
git clone --depth 1 --branch 1.8.5 https://github.com/BLAKE3-team/BLAKE3.git build/BLAKE3
b3=build/BLAKE3/c
portable="-DBLAKE3_NO_SSE2 -DBLAKE3_NO_SSE41 -DBLAKE3_NO_AVX2 -DBLAKE3_NO_AVX512 -DBLAKE3_USE_NEON=0"
make BLAKE3_CFLAGS="-I$b3" \
	BLAKE3_LIBS="-O2 $portable $b3/blake3.c $b3/blake3_dispatch.c $b3/blake3_portable.c"
```

Continue with [installation for your account](#install-for-your-account).
