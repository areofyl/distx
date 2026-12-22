#ifndef __OpenBSD__
#define _POSIX_C_SOURCE 200809L
#endif

#include "workspace.h"

#include <blake3.h>
#include <dirent.h>
#include <errno.h>
#include <limits.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>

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

static int preview_file(const char *path, const char *relative, mode_t mode) {
	FILE *file = fopen(path, "rb");
	if (!file) {
		perror(path);
		return 1;
	}

	unsigned char buffer[64 * 1024];
	bool executable = mode & (S_IXUSR | S_IXGRP | S_IXOTH);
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

	if (printf("%s  %s\n", hash, relative) < 0) {
		perror("stdout");
		return 1;
	}
	return 0;
}

static int scan_directory(char path[PATH_MAX], size_t prefix) {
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
			!strcmp(name, ".distx"))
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
			status = scan_directory(path, prefix);
		else if (S_ISREG(st.st_mode) && !generated_file(name))
			status = preview_file(path, path + prefix, st.st_mode);
		if (status)
			break;
	}

	for (int i = 0; i < count; i++)
		free(entries[i]);
	free(entries);
	return status;
}

int preview_workspace(const char *directory) {
	char path[PATH_MAX];
	size_t length = strlen(directory);
	if (length >= sizeof(path)) {
		errno = ENAMETOOLONG;
		perror(directory);
		return 1;
	}
	memcpy(path, directory, length + 1);
	int status = scan_directory(path, 0);
	if (fflush(stdout) == EOF) {
		perror("stdout");
		return 1;
	}
	return status;
}
