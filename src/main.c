#ifndef __OpenBSD__
#define _POSIX_C_SOURCE 200809L
#endif

#include "hooks.h"
#include "process.h"
#include "protocol.h"
#include "scheduler.h"
#include "session.h"
#include "workspace.h"

#include <errno.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

#if DISTX_ADAPTERS
#define MODE_OPTIONS "[--generic|--adapters]"
#else
#define MODE_OPTIONS "[--generic]"
#endif

static int usage(const char *program) {
	fprintf(stderr, "Usage: %s run [filters] " MODE_OPTIONS " [--verbose] [--profile] [--sync|--no-sync] [--output <path> ...|--reuse-output <path>] [--host <host>] <command> [args...]\n", program);
	fprintf(stderr, "       %s build [filters] " MODE_OPTIONS " [--verbose] [--profile] [--report-only|--output <path> ...] [--host <host>] <command> [args...]\n", program);
	fprintf(stderr, "       %s connect|disconnect <host>\n", program);
	fprintf(stderr, "       %s exec <host> <command> [args...]\n", program);
	fprintf(stderr, "       %s ping <host> [-c count]\n", program);
	fprintf(stderr, "       %s sync --dry-run [--print0] " MODE_OPTIONS " [--verbose] [filters] <directory>\n", program);
	fprintf(stderr, "       %s workspace list|remove|prune|limit <host> [options]\n", program);
	fprintf(stderr, "       %s worker\n", program);
	return 1;
}

int main(int argc, char *argv[]) {
	if (tools.wrap && argc) {
		int status = tools.wrap(argc, argv);
		if (status >= 0)
			return status;
	}

	if (argc == 2 && strcmp(argv[1], "--help") == 0) {
		puts("Usage: distx run [filters] " MODE_OPTIONS " [--verbose] [--profile] [--sync|--no-sync] [--output <path> ...|--reuse-output <path>] [--host <host>] <command> [args...]\n"
			"       distx build [filters] " MODE_OPTIONS " [--verbose] [--profile] [--report-only|--output <path> ...] [--host <host>] <command> [args...]\n"
			"       distx connect|disconnect <host>\n"
			"       distx exec <host> <command> [args...]\n"
			"       distx ping <host> [-c count]\n"
			"       distx sync --dry-run [--print0] " MODE_OPTIONS " [--verbose] [filters] <directory>\n"
#ifdef __linux__
			"       distx record-inputs <new-list> <local-command> [args...]\n"
#endif
			"       distx workspace list <host>\n"
			"       distx workspace remove <host> <id> [--apply]\n"
			"       distx workspace prune <host> --max-mib <size> [--apply]\n"
			"       distx workspace limit <host> <MiB|off> [--apply]\n"
			"       distx worker\n"
			"\nCommands:\n"
			"  run        Run a command directly. Use --sync to send the project first.\n"
			"  build      Run any command and return likely build products from the worker\n"
			"             Generic builds use execute bits. Use --output for other files. Requires Python 3.\n"
			"             Remote builds sync the project first.\n"
#ifdef __linux__
			"  record-inputs  Trace file reads and checks during a clean local build (Linux ptrace).\n"
			"                 Review before --inputs-from. Repeat when dependencies or configuration change.\n"
#endif
			"  connect    Reuse SSH workers for workspace builds, exec and ping\n"
			"  disconnect Close the session after the current command\n"
			"  exec       Execute directly on one host without syncing or interpreting the command\n"
			"  ping       Measure worker round trips in one session (default 1)\n"
#if DISTX_BLAKE3
			"  sync       Preview BLAKE3 hashes and input paths locally\n"
#else
			"  sync       Preview SHA-256 hashes and input paths locally\n"
#endif
			"  workspace  Inspect caches or preview removal of idle trees, oldest first. --apply deletes.\n"
			"             limit sets an ongoing soft budget for this worker account (default off).\n"
			"  worker     Serve PING, EXEC, EXECV, EXECI and QUIT on stdin\n"
			"\nOptions:\n"
			"  --host <host>  Run via SSH or use localhost to run locally\n"
			"  --sync         Sync the current directory before any remote command\n"
			"  --no-sync      Run directly without workspace sync or adapters\n"
			"  --generic      Use generic mode (default). Tool names do not trigger sync.\n"
			"                 Generated files may be included. Preview with sync --dry-run .\n"
#if DISTX_ADAPTERS
			"  --adapters     Enable tool-specific syncing, compiler handling and output detection.\n"
#endif
			"  --print0       List only NUL-separated paths in a sync preview\n"
			"  --tracked      Only send files in the Git index, using their working copies\n"
			"  --include PATH Only send named files or trees, including generated inputs (repeatable)\n"
			"  --inputs-from FILE  Sync exact project-relative files, one per line, instead of --include\n"
			"                 Missing or excluded entries fail the scan. Refresh after dependency changes.\n"
			"  --exclude PATH Omit a file or tree, even if tracked or included (repeatable)\n"
			"                 Filters imply sync. Use relative paths. Git ignores and private exclusions still apply.\n"
			"  --report-only  With build, list regular file changes without downloading anything\n"
			"  --output <path>  Return a workspace-relative file after success (repeatable)\n"
			"  --reuse-output <path>  One output only. A connected worker may skip a repeated build\n"
			"                 Use only for deterministic outputs controlled by the command and synced files.\n"
			"                 Use --output when external dependencies or the toolchain can change.\n"
			"                 A hit skips all side effects and does not replay stdout or stderr.\n"
			"  --verbose      Explain host choice and workspace input exclusions on stderr\n"
			"  --profile      Print stage timings to stderr, including workspace transfers\n"
			"  --help         Show help\n"
			"  --version      Show version\n"
			"\nRemote workspaces (Python 3 on both machines):\n"
			"  Preview with distx sync --dry-run . before using a trusted host.\n"
			"  Use distx build --output <path> to override automatic selection.\n"
			"\nEnvironment:\n"
			"  DISTX_COMPRESS   0 disables workspace compression (on by default)\n"
			"  DISTX_DOWNLOAD_KIB  Limit workspace artifact downloads in KiB/s (0 is unlimited)\n"
			"  DISTX_HOST     Default host unless --host is given\n"
			"  DISTX_HOSTS    Use available host[/slots] entries (default 1 per host)\n"
			"                 Example: DISTX_HOSTS=\"localhost/4 foo/8\"");
		if (tools.help)
			fputs(tools.help, stdout);
		else
			puts("\nGeneric-only build. Use build or run --sync to send a workspace.");
		return 0;
	}

	if (argc == 2 && strcmp(argv[1], "--version") == 0) {
		puts("distx 0.1.0-alpha.1");
		return 0;
	}

	if (argc >= 4 && !strcmp(argv[1], "workspace"))
		return manage_workspaces(&argv[2]);

#ifdef __linux__
	if (argc >= 4 && !strcmp(argv[1], "record-inputs"))
		return record_inputs(&argv[2]);
#endif
	if (argc == 2 && strcmp(argv[1], "worker") == 0)
		return run_worker();

	if (argc == 3 && (!strcmp(argv[1], "connect") || !strcmp(argv[1], "disconnect"))) {
		if (!*argv[2] || argv[2][0] == '-')
			return usage(argv[0]);
		return manage_session(argv[2], !strcmp(argv[1], "connect"));
	}

	if (argc >= 4 && !strcmp(argv[1], "exec")) {
		if (!*argv[2] || argv[2][0] == '-')
			return usage(argv[0]);
		if (!strcmp(argv[2], "localhost"))
			return run_stage("Local execution", &argv[3], STDIN_FILENO, STDOUT_FILENO);
		return worker_session(argv[2], 0, &argv[3], STDIN_FILENO, STDOUT_FILENO);
	}

	if (argc >= 3 && !strcmp(argv[1], "ping")) {
		if (!*argv[2] || argv[2][0] == '-')
			return usage(argv[0]);
		if (argc == 3)
			return worker_session(argv[2], 1, NULL, STDIN_FILENO, STDOUT_FILENO);
		if (argc != 5 || strcmp(argv[3], "-c"))
			return usage(argv[0]);
		char *end;
		errno = 0;
		long count = strtol(argv[4], &end, 10);
		if (errno || *end || count < 1 || count > INT_MAX)
			return usage(argv[0]);
		return worker_session(argv[2], count, NULL, STDIN_FILENO, STDOUT_FILENO);
	}

	bool preview = argc >= 4 && !strcmp(argv[1], "sync") && !strcmp(argv[2], "--dry-run");
	bool build = argc >= 3 && !strcmp(argv[1], "build");
	if (argc < 3 || (!preview && !build && strcmp(argv[1], "run") != 0))
		return usage(argv[0]);

	enum { DEFAULT_MODE, GENERIC_MODE, ADAPTER_MODE } mode = DEFAULT_MODE;
	enum sync_mode sync = build ? SYNC_ON : SYNC_AUTO;
	char *host = NULL;
	struct selection files = {.mode = build ? OUTPUT_AUTO : OUTPUT_EXPLICIT};
	if (preview)
		files.format = SCAN_PREVIEW_HASHES;
	int i = preview ? 3 : 2;
	while (i < argc) {
		if (preview && !strcmp(argv[i], "--print0")) {
			files.format = SCAN_PREVIEW_PATHS;
			i++;
		} else if (!strcmp(argv[i], "--tracked")) {
			files.tracked_only = true;
			i++;
		} else if (!strcmp(argv[i], "--inputs-from")) {
			if (i + 1 == argc || files.inputs_from || files.limited || !*argv[i + 1])
				return usage(argv[0]);
			files.inputs_from = argv[i + 1];
			i += 2;
		} else if (!strcmp(argv[i], "--include") || !strcmp(argv[i], "--exclude")) {
			if (files.inputs_from && !strcmp(argv[i], "--include"))
				return usage(argv[0]);
			if (i + 1 == argc || select_path(&files, argv[i+1], !strcmp(argv[i], "--exclude")))
				return usage(argv[0]);
			i += 2;
		} else if (strcmp(argv[i], "--verbose") == 0) {
			files.verbose = true;
			i++;
		} else if (!strcmp(argv[i], "--generic") || !strcmp(argv[i], "--adapters")) {
			bool adapters = !strcmp(argv[i], "--adapters");
			if (adapters && !DISTX_ADAPTERS) {
				fprintf(stderr, "distx: --adapters unavailable in this generic-only build\n");
				return 1;
			}
			if (mode != DEFAULT_MODE && adapters != (mode == ADAPTER_MODE)) {
				fprintf(stderr, "distx: --generic and --adapters are mutually exclusive\n");
				return 1;
			}
			mode = adapters ? ADAPTER_MODE : GENERIC_MODE;
			i++;
		} else if (preview) {
			break;
		} else if (!strcmp(argv[i], "--sync") || !strcmp(argv[i], "--no-sync")) {
			if (sync != SYNC_AUTO)
				return usage(argv[0]);
			sync = !strcmp(argv[i++], "--sync") ? SYNC_ON : SYNC_OFF;
		} else if (build && !strcmp(argv[i], "--report-only")) {
			if (files.mode != OUTPUT_AUTO)
				return usage(argv[0]);
			files.mode = OUTPUT_REPORT;
			i++;
		} else if (!strcmp(argv[i], "--output") || !strcmp(argv[i], "--reuse-output")) {
			bool reuse = !strcmp(argv[i], "--reuse-output");
			if (files.mode == OUTPUT_REPORT || files.mode == OUTPUT_REUSE ||
				(reuse && (build || files.output_count)) ||
				i + 1 >= argc || !*argv[i + 1] || *argv[i + 1] == '-')
				return usage(argv[0]);
			files.mode = reuse ? OUTPUT_REUSE : OUTPUT_EXPLICIT;
			if (!files.outputs) {
				files.outputs = calloc((size_t)argc / 2, sizeof(*files.outputs));
				if (!files.outputs) {
					perror("output paths");
					return 1;
				}
			}
			files.outputs[files.output_count++] = argv[i + 1];
			i += 2;
		} else if (strcmp(argv[i], "--profile") == 0) {
			enable_profiling();
			i++;
		} else if (strcmp(argv[i], "--host") == 0) {
			if (host || i + 1 >= argc || !argv[i + 1][0] || argv[i + 1][0] == '-')
				return usage(argv[0]);
			host = argv[i + 1];
			i += 2;
		} else {
			break;
		}
	}
	files.generic = mode != ADAPTER_MODE;
	if (preview) {
		int status = i + 1 == argc ? preview_workspace(argv[i], &files) : usage(argv[0]);
		free(files.rules);
		return status;
	}
	bool filtered = files.count || files.inputs_from || files.tracked_only || files.output_count;
	if (i == argc || (filtered && sync == SYNC_OFF))
		return usage(argv[0]);

	if (filtered && sync == SYNC_AUTO)
		sync = SYNC_ON;
	int status = run_job(host, &argv[i], argc - i, sync, &files);
	free(files.outputs);
	free(files.rules);
	return status;
}
