#define _POSIX_C_SOURCE 200809L
#include "compiler.h"

#include <string.h>
#include <unistd.h>

/* Convenience defaults for run. Explicit sync modes and generic commands
 * never consult this list. */
static bool auto_sync(char *args[]) {
	const char *tool = strrchr(args[0], '/');
	tool = tool ? tool + 1 : args[0];
	if (!strcmp(tool, "make") || !strcmp(tool, "gmake") || !strcmp(tool, "ninja"))
		return true;
	if (!args[1])
		return false;
	bool build = !strcmp(args[1], "build") || !strcmp(args[1], "test");
	if (!strcmp(tool, "cargo"))
		return build || !strcmp(args[1], "check") || !strcmp(args[1], "run");
	return !strcmp(tool, "go") && build;
}

static struct command_plan plan_command(char *args[], int count) {
	struct command_plan plan = {.workspace = auto_sync(args)};
	if (!plan.workspace)
		plan.prefer_local = !plan_compilation(args, count, &plan);
	return plan;
}

static bool generated(const char *name, bool directory) {
	if (directory)
		return !strcmp(name, "build") || !strcmp(name, "target") || !strcmp(name, "__pycache__");

	const char *ext = strrchr(name, '.');
	return ext && (!strcmp(ext, ".o") || !strcmp(ext, ".a") || !strcmp(ext, ".so") ||
		!strcmp(ext, ".bc") || !strcmp(ext, ".pyc") || !strcmp(ext, ".class") ||
		!strcmp(ext, ".rlib"));
}

/* Recognize untracked ELF programs without consuming the scanner's input. */
static int compiled(int fd) {
	char header[4];
	ssize_t n = pread(fd, header, sizeof(header), 0);
	if (n < 0)
		return -1;
	return n == (ssize_t)sizeof(header) && !memcmp(header, "\177ELF", sizeof(header));
}

const struct tool_hooks tools = {
	.wrap = wrap_compiler,
	.generated = generated,
	.compiled = compiled,
	.plan = plan_command,
	.help = "\nOptional build tool adapters (--adapters):\n"
		"  With run, make, gmake, ninja, cargo build/check/test/run and go build/test sync automatically.\n"
		"  With build, use Cargo reports and filename hints for libraries and packages.\n"
		"  Use sync --dry-run --adapters . to preview tool-specific exclusions.\n"
		"  For cargo build/check, map SSH hosts to remote executables in ~/.distx/cargo.json\n"
		"  e.g. {\"builder\":\"/opt/cross/bin/cargo\"}. Explicit Cargo paths take priority.\n"
		"\nCompiler wrapper (optional):\n"
		"  distx compiler <compiler> [args...]  Preprocess locally and distribute C object builds\n"
		"  Or symlink distx as cc, gcc, clang or a target-prefixed/versioned driver in PATH.\n"
		"  Keep the real compiler on PATH. Links, probes, dependency files and C++ run locally.\n"
		"  DISTX_REMOTE_CC overrides the worker compiler (default: requested driver name).\n"
		"\nRemote C compilation with --adapters:\n"
		"  cc -c file.c -o file.o  Send one source and save the object locally\n"
		"  make -j12 CC=\"distx run --adapters cc\"  Distribute C compilations and link locally\n"
		"  DISTX_REMOTE_CC  Preprocess locally and use this remote C compiler\n"
		"  DISTX_REMOTE_CARGO  Override the host mapping for remote cargo build/check\n"
		"  DISTX_COMPRESS=1 enables zstd for per-file C compilation\n"
};
