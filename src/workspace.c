#ifndef __OpenBSD__
#define _POSIX_C_SOURCE 200809L
#endif

#include "workspace.h"
#include "process.h"
#include "session.h"

#include <arpa/inet.h>
#include <blake3.h>
#include <dirent.h>
#include <errno.h>
#include <inttypes.h>
#include <limits.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <unistd.h>

static bool build_directory(const char *name) {
	return !strcmp(name, "build") || !strcmp(name, "target") ||
		!strcmp(name, ".distx-test") || !strcmp(name, "__pycache__");
}

static bool generated_file(const char *name) {
	if (!strncmp(name, ".distx-slots-", sizeof(".distx-slots-") - 1) ||
		!strncmp(name, ".distx-rotation-", sizeof(".distx-rotation-") - 1))
		return true;

	const char *ext = strrchr(name, '.');
	return ext && (!strcmp(ext, ".o") || !strcmp(ext, ".a") || !strcmp(ext, ".so") ||
		!strcmp(ext, ".bc") || !strcmp(ext, ".pyc") || !strcmp(ext, ".class") ||
		!strcmp(ext, ".rlib"));
}

static int hash_file(const char *path, const char *relative, const struct stat *st, FILE *manifest) {
	FILE *file = fopen(path, "rb");
	if (!file) {
		perror(path);
		return 1;
	}

	unsigned char buffer[64 * 1024];
	bool executable = st->st_mode & (S_IXUSR | S_IXGRP | S_IXOTH);
	size_t n = fread(buffer, 1, executable ? 4 : sizeof(buffer), file);
	/* Keep executable scripts, but skip compiled ELF programs without a suffix. */
	if (executable && n == 4 && !memcmp(buffer, "\177ELF", 4)) {
		fclose(file);
		return 0;
	}

	blake3_hasher hasher;
	blake3_hasher_init(&hasher);
	while (n && !ferror(file)) {
		blake3_hasher_update(&hasher, buffer, n);
		n = fread(buffer, 1, sizeof(buffer), file);
	}
	if (ferror(file)) {
		perror(path);
		fclose(file);
		return 1;
	}
	fclose(file);

	unsigned char digest[BLAKE3_OUT_LEN];
	blake3_hasher_finalize(&hasher, digest, sizeof(digest));
	static const char hex[] = "0123456789abcdef";
	char hash[2 * BLAKE3_OUT_LEN + 1];
	for (size_t i = 0; i < sizeof(digest); i++) {
		hash[2 * i] = hex[digest[i] >> 4];
		hash[2 * i + 1] = hex[digest[i] & 15];
	}
	hash[sizeof(hash) - 1] = '\0';

	/* NUL terminates each record so filenames may contain whitespace. */
	if (fprintf(manifest, "%s %d %jd %jd %ld %s%c", hash, executable, (intmax_t)st->st_size,
		(intmax_t)st->st_mtim.tv_sec, st->st_mtim.tv_nsec, relative, 0) < 0) {
		perror("workspace manifest");
		return 1;
	}
	return 0;
}

static int scan_directory(char path[PATH_MAX], size_t prefix, FILE *manifest) {
	struct dirent **entries;
	int count = scandir(path, &entries, NULL, alphasort);
	if (count < 0) {
		perror(path);
		return 1;
	}

	/* Each recursive call appends to the same buffer after its directory. */
	size_t offset = strlen(path);
	if (offset && path[offset - 1] != '/')
		path[offset++] = '/';
	if (!prefix)
		prefix = offset;

	int status = 0;
	for (int i = 0; i < count; i++) {
		const char *name = entries[i]->d_name;
		if (!strcmp(name, ".") || !strcmp(name, "..") || !strcmp(name, ".git") ||
			!strcmp(name, ".distx") || !strcmp(name, ".ssh") || !strcmp(name, ".gnupg") ||
			!strcmp(name, ".aws") || !strcmp(name, ".netrc") || !strcmp(name, ".env") ||
			!strncmp(name, ".env.", 5))
			continue;

		size_t length = strlen(name);
		if (offset + length >= PATH_MAX) {
			errno = ENAMETOOLONG;
			perror(name);
			status = 1;
			break;
		}
		memcpy(path + offset, name, length + 1);

		struct stat st;
		if (lstat(path, &st) < 0) {
			perror(path);
			status = 1;
			break;
		}
		if (S_ISDIR(st.st_mode) && !build_directory(name))
			status = scan_directory(path, prefix, manifest);
		else if (S_ISREG(st.st_mode) && !generated_file(name))
			status = hash_file(path, path + prefix, &st, manifest);
		if (status)
			break;
	}

	for (int i = 0; i < count; i++)
		free(entries[i]);
	free(entries);
	return status;
}

static char sync_helper[] =
#include "../build/sync.inc"
;

_Noreturn void exec_workspace_worker(char *host) {
	execlp("python3", "python3", "-I", "-c", sync_helper, "--serve", host, (char *)NULL);
	_exit(127);
}

/* The helper filters ignored paths and outputs before returning the canonical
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

static int process_workspace(const char *directory, char *host, char *args[], bool verbose, char *output, bool reuse) {
	char path[PATH_MAX];
	size_t length = strlen(directory);
	if (length >= sizeof(path)) {
		errno = ENAMETOOLONG;
		perror(directory);
		return 1;
	}
	memcpy(path, directory, length + 1);
	FILE *manifest = tmpfile();
	if (!manifest) {
		perror("workspace manifest");
		return 1;
	}
	int status = 1;
	double scan = profiling() ? now_ms() : 0;
	if (scan_directory(path, 0, manifest))
		goto done;
	if (profiling())
		report_time("Local workspace scan", scan);
	if (fseek(manifest, 0, SEEK_SET)) {
		perror("workspace manifest");
		goto done;
	}

	/* Keep these flag bits in sync with workspace() in sync.py. */
	char flags[12];
	snprintf(flags, sizeof(flags), "%d", (verbose ? 1 : 0) | (profiling() ? 2 : 0) | (reuse ? 4 : 0));

	/* Pipes and sockets can be unbounded. Keep their streaming SSH path. */
	struct stat input;
	bool streaming = fstat(STDIN_FILENO, &input) < 0 ||
		S_ISFIFO(input.st_mode) || S_ISSOCK(input.st_mode);
	if (host && !streaming) {
		double start = now_ms();
		int session = open_workspace(host, fileno(manifest));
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
		"python3", "-I", "-c", sync_helper, number, (char *)directory,
		host ? host : "", flags, output ? output : ""
	};
	size_t count = 0, start = sizeof(prefix) / sizeof(*prefix);
	while (args && args[count])
		count++;
	char **command = calloc(start + count + 1, sizeof(*command));
	if (command) {
		memcpy(command, prefix, sizeof(prefix));
		if (count)
			memcpy(command + start, args, count * sizeof(*args));
		status = run_stage("Workspace helper", command, STDIN_FILENO, STDOUT_FILENO);
		free(command);
	} else {
		perror("workspace command");
	}
	close(fd);
done:
	fclose(manifest);
	return status;
}

int preview_workspace(const char *directory) {
	return process_workspace(directory, NULL, NULL, false, NULL, false);
}

int run_workspace(char *host, char *args[], bool verbose, char *output, bool reuse) {
	char path[PATH_MAX];
	struct stat cwd, home;
	const char *dir = getenv("HOME");
	if (stat(".", &cwd) < 0 || !getcwd(path, sizeof(path))) {
		perror("workspace");
		return 1;
	}
	if (!strcmp(path, "/") || (dir && !stat(dir, &home) &&
		home.st_dev == cwd.st_dev && home.st_ino == cwd.st_ino)) {
		fprintf(stderr, "[distx] Refusing to sync home or root. Run from a project directory.\n");
		return 1;
	}

	return process_workspace(".", host, args, verbose, output, reuse);
}
