#ifndef __OpenBSD__
#define _POSIX_C_SOURCE 200809L
#endif

#include "compiler.h"
#include "../scheduler.h"

#include <errno.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

static const char *basename_of(const char *path) {
	const char *slash = strrchr(path, '/');
	return slash ? slash + 1 : path;
}

/* Match a driver with an optional target tuple and numeric version suffix. */
enum compiler_kind compiler_kind(const char *path) {
	const char *name = basename_of(path);
	const char *end = name + strlen(name);
	const char *suffix = strrchr(name, '-');
	if (suffix && suffix[1] >= '0' && suffix[1] <= '9' &&
		suffix + 1 + strspn(suffix + 1, "0123456789.") == end)
		end = suffix;

	const char *driver = end;
	while (driver > name && driver[-1] != '-')
		driver--;
	if (driver != name && !memchr(name, '-', driver - name - 1))
		return NOT_COMPILER;

	static const struct {
		const char *name;
		enum compiler_kind kind;
	} drivers[] = {
		{"cc", C_COMPILER}, {"gcc", C_COMPILER}, {"clang", C_COMPILER},
		{"c++", LOCAL_COMPILER}, {"g++", LOCAL_COMPILER}, {"clang++", LOCAL_COMPILER},
		{"c89", LOCAL_COMPILER}, {"c99", LOCAL_COMPILER}
	};
	size_t len = end - driver;
	for (size_t i = 0; i < sizeof(drivers) / sizeof(drivers[0]); i++)
		if (strlen(drivers[i].name) == len && !memcmp(driver, drivers[i].name, len))
			return drivers[i].kind;
	return NOT_COMPILER;
}

/* Preserve the driver's name (including its target) and skip all links to
 * this executable, even when the wrapper directory occurs twice in PATH. */
static bool lookup(const char *name, const struct stat *skip, char path[PATH_MAX]) {
	const char *dir = getenv("PATH");
	while (dir) {
		const char *next = strchr(dir, ':');
		size_t len = next ? (size_t)(next - dir) : strlen(dir);
		int n = snprintf(path, PATH_MAX, "%.*s/%s", len ? (int)len : 1, len ? dir : ".", name);
		struct stat st;
		if (n > 0 && n < PATH_MAX && !stat(path, &st) && S_ISREG(st.st_mode) &&
			(!skip || st.st_dev != skip->st_dev || st.st_ino != skip->st_ino) &&
			!access(path, X_OK))
			return true;
		dir = next ? next + 1 : NULL;
	}
	return false;
}

int wrap_compiler(int count, char *args[]) {
	const char *self = args[0];
	if (compiler_kind(self) == NOT_COMPILER) {
		if (count < 2 || strcmp(args[1], "compiler"))
			return -1;
		if (count < 3 || compiler_kind(args[2]) == NOT_COMPILER) {
			fprintf(stderr, "Usage: distx compiler <compiler> [args...]\n");
			return 1;
		}
		args += 2;
		count -= 2;
	}

	char path[PATH_MAX];
	struct stat wrapper, driver;
	if (!strchr(self, '/')) {
		if (!lookup(self, NULL, path)) {
			fprintf(stderr, "distx: cannot locate wrapper %s in PATH\n", self);
			return 127;
		}
		self = path;
	}
	if (stat(self, &wrapper)) {
		perror(self);
		return 127;
	}
	const char *name = basename_of(args[0]);
	if (!strchr(args[0], '/') || (!stat(args[0], &driver) &&
		driver.st_dev == wrapper.st_dev && driver.st_ino == wrapper.st_ino)) {
		if (!lookup(name, &wrapper, path)) {
			fprintf(stderr, "distx: cannot find real compiler %s in PATH\n", name);
			return 127;
		}
		args[0] = path;
	}

	/* Even DISTX_HOST must never send a link or a configure probe over SSH. */
	struct command_plan plan = {0};
	if (!plan_compilation(args, count, &plan) || !plan.execute) {
		execv(args[0], args);
		int status = errno == ENOENT ? 127 : 126;
		perror(args[0]);
		return status;
	}
	const char *remote = getenv("DISTX_REMOTE_CC");
	if ((!remote || !*remote) && setenv("DISTX_REMOTE_CC", name, 1)) {
		perror("DISTX_REMOTE_CC");
		return 1;
	}
	struct selection files = {0};
	return run_job(NULL, args, count, SYNC_AUTO, &files);
}
