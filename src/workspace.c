#ifndef __OpenBSD__
#define _POSIX_C_SOURCE 200809L
#endif

#include "workspace.h"
#include "process.h"
#include "session.h"
#include "scan.h"

#include <arpa/inet.h>
#include <blake3.h>
#include <limits.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <unistd.h>

static char sync_helper[] =
#include "../build/sync.inc"
;

_Noreturn void exec_workspace_worker(char *host) {
	execlp("python3", "python3", "-I", "-c", sync_helper, "--serve", host, (char *)NULL);
	_exit(127);
}

/* The helper excludes the output before returning the canonical
 * manifest to this process, which already links libblake3. */
static bool hash_manifest(int fd, FILE *request) {
	uint32_t length;
	if (recv(fd, &length, sizeof(length), MSG_WAITALL) != sizeof(length))
		return false;

	blake3_hasher hasher;
	blake3_hasher_init(&hasher);
	unsigned char buffer[64 * 1024];
	size_t remaining = ntohl(length);
	while (remaining) {
		size_t chunk = remaining < sizeof(buffer) ? remaining : sizeof(buffer);
		ssize_t n = read(fd, buffer, chunk);
		if (n <= 0)
			return false;
		blake3_hasher_update(&hasher, buffer, n);
		remaining -= n;
	}
	unsigned char digest[BLAKE3_OUT_LEN];
	blake3_hasher_finalize(&hasher, digest, sizeof(digest));
	return fwrite(digest, 1, sizeof(digest), request) == sizeof(digest) && !fflush(request);
}

/* Keep local invocation data off the SSH connection. NUL separators preserve
 * empty arguments, whitespace and newlines. Keep the socket open until done. */
static int connected_workspace(int fd, char *args[], const char *flags, char *output) {
	extern char **environ;
	char cwd[PATH_MAX];
	FILE *request = fdopen(fd, "w");
	if (!request || !getcwd(cwd, sizeof(cwd))) {
		perror("workspace request");
		if (request)
			fclose(request);
		else
			close(fd);
		return 1;
	}
	mode_t mask = umask(0);
	umask(mask);
	if (!output)
		output = "";
	size_t size = strlen(cwd) + strlen(output) + 3;
	for (char **entry = environ; *entry; entry++)
		size += strlen(*entry) + 1;
	for (char **arg = args; *arg; arg++)
		size += strlen(*arg) + 1;
	fprintf(request, "%u %s %zu\n%s%c%s%c", (unsigned)mask, flags, size, cwd, 0, output, 0);
	for (char **entry = environ; *entry; entry++)
		fprintf(request, "%s%c", *entry, 0);
	fputc(0, request);
	for (; *args; args++)
		fprintf(request, "%s%c", *args, 0);

	unsigned char status;
	if (ferror(request) || fflush(request) || !hash_manifest(fd, request) ||
		read(fd, &status, 1) != 1) {
		fprintf(stderr, "distx: local workspace helper failed\n");
		status = 1;
	}
	fclose(request);
	return status;
}

static int run_helper(char *args[], char *prefix[], size_t start) {
	size_t count = 0;
	while (args[count])
		count++;
	char **command = calloc(start + count + 1, sizeof(*command));
	if (!command) {
		perror("workspace command");
		return 1;
	}
	memcpy(command, prefix, start * sizeof(*prefix));
	memcpy(command + start, args, count * sizeof(*args));
	int status = run_stage("Workspace helper", command, STDIN_FILENO, STDOUT_FILENO);
	free(command);
	return status;
}

static int process_workspace(char *host, char *args[], unsigned options, char *output, struct selection *files) {
	FILE *manifest = tmpfile();
	if (!manifest) {
		perror("workspace manifest");
		return 1;
	}
	int status = 1;
	double scan = profiling() ? now_ms() : 0;
	if (scan_workspace(".", manifest, files))
		goto done;
	if (profiling())
		report_time("Local workspace scan", scan);
	if (fseek(manifest, 0, SEEK_SET)) {
		perror("workspace manifest");
		goto done;
	}

	char flags[12];
	snprintf(flags, sizeof(flags), "%u", options);

	/* Pipes and sockets can be unbounded. Keep their streaming SSH path. */
	struct stat input;
	bool streaming = fstat(STDIN_FILENO, &input) < 0 ||
		S_ISFIFO(input.st_mode) || S_ISSOCK(input.st_mode);
	if (!streaming) {
		double start = now_ms();
		/* Require a helper that understands explicit inputs in the manifest. */
		int session = open_workspace(host, fileno(manifest), 'F');
		if (session != -1) {
			if (session < 0)
				perror("workspace descriptors");
			else
				status = connected_workspace(session, args, flags, output);
			if (profiling())
				report_time("Workspace helper", start);
			goto done;
		}
	}

	/* Leave the command's stdin intact and pass the manifest on a separate fd. */
	int fd = dup(fileno(manifest));
	if (fd < 0) {
		perror("workspace manifest");
		goto done;
	}
	char number[32];
	snprintf(number, sizeof(number), "%d", fd);
	char *prefix[] = {
		"python3", "-I", "-c", sync_helper, number, host, flags, output ? output : ""
	};
	status = run_helper(args, prefix, sizeof(prefix) / sizeof(*prefix));
	close(fd);
done:
	fclose(manifest);
	return status;
}

int manage_workspaces(char *args[]) {
	char *prefix[] = {"python3", "-I", "-c", sync_helper, "--storage"};
	return run_helper(args, prefix, sizeof(prefix) / sizeof(*prefix));
}

int preview_workspace(const char *directory, struct selection *files) {
	return scan_workspace(directory, NULL, files);
}

int run_workspace(char *host, char *args[], unsigned flags, char *output, struct selection *files) {
	char path[PATH_MAX];
	struct stat cwd, home;
	const char *dir = getenv("HOME");
	const char *limit = getenv("DISTX_DOWNLOAD_KIB");
	if (limit && (!*limit || strlen(limit) > 9 || limit[strspn(limit, "0123456789")])) {
		fprintf(stderr, "distx: DISTX_DOWNLOAD_KIB must be an integer from 0 to 999999999\n");
		return 1;
	}
	if (stat(".", &cwd) < 0 || !getcwd(path, sizeof(path))) {
		perror("workspace");
		return 1;
	}
	if (!strcmp(path, "/") || (dir && !stat(dir, &home) &&
		home.st_dev == cwd.st_dev && home.st_ino == cwd.st_ino)) {
		fprintf(stderr, "[distx] Refusing to sync home or root. Run from a project directory.\n");
		return 1;
	}

	if (!strcmp(host, "localhost")) {
		char *prefix[] = {"python3", "-I", "-c", sync_helper, "--local"};
		return run_helper(args, prefix, sizeof(prefix) / sizeof(*prefix));
	}
	return process_workspace(host, args, flags, output, files);
}
