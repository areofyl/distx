/* Experimental, dynamically linked builds only. Ask once after a failed
 * lookup, before the application observes ENOENT. Never intercept writes. */
#define _GNU_SOURCE
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>

#include <dirent.h>
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

static int request(const char *path, int listing) {
	int saved = errno;
	const char *socket_path = getenv("DISTX_PROBE_SOCKET");
	if ((!listing && saved != ENOENT) || !socket_path || !*path)
		return 0;

	char absolute[2 * PATH_MAX];
	const char *name = path;
	char answer = 0;
	int fd = -1;
	if (*path != '/') {
		char cwd[PATH_MAX];
		if (!getcwd(cwd, sizeof(cwd)) ||
				snprintf(absolute, sizeof(absolute), "%s/%s", cwd, path) >= (int)sizeof(absolute))
			goto done;
		name = absolute;
	}
	struct sockaddr_un address = {.sun_family = AF_UNIX};
	if (strlen(socket_path) >= sizeof(address.sun_path))
		goto done;
	strcpy(address.sun_path, socket_path);
	fd = socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0);
	if (fd < 0 || connect(fd, (struct sockaddr *)&address, sizeof(address)) < 0)
		goto done;
	size_t length = strlen(name) + 1;
	if (send(fd, listing ? "D" : "F", 1, MSG_NOSIGNAL) == 1 &&
			send(fd, name, length, MSG_NOSIGNAL) == (ssize_t)length)
		recv(fd, &answer, 1, 0);
done:
	if (fd >= 0)
		close(fd);
	errno = saved;
	return answer == 'Y';
}

#define LOOKUP(func, type) \
	int func(const char *path, type arg) { \
		int (*next)(const char *, type) = dlsym(RTLD_NEXT, #func); \
		int status = next(path, arg); \
		return status < 0 && request(path, 0) ? next(path, arg) : status; \
	}

LOOKUP(stat, struct stat *)
LOOKUP(lstat, struct stat *)
LOOKUP(access, int)

#define STREAM(func) \
	FILE *func(const char *path, const char *mode) { \
		FILE *(*next)(const char *, const char *) = dlsym(RTLD_NEXT, #func); \
		FILE *f = next(path, mode); \
		return !f && *mode == 'r' && !strchr(mode, '+') && request(path, 0) ? next(path, mode) : f; \
	}

static int takes_mode(int flags) {
#ifdef O_TMPFILE
	if ((flags & O_TMPFILE) == O_TMPFILE)
		return 1;
#endif
	return flags & O_CREAT;
}

#define OPEN(func) \
	int func(const char *path, int flags, ...) { \
		int (*next)(const char *, int, ...) = dlsym(RTLD_NEXT, #func); \
		if (takes_mode(flags)) { \
			va_list args; \
			va_start(args, flags); \
			int mode = va_arg(args, int); \
			va_end(args); \
			return next(path, flags, mode); \
		} \
		int fd = next(path, flags); \
		return fd < 0 && (flags & (O_ACCMODE | O_TRUNC)) == O_RDONLY && request(path, 0) \
			? next(path, flags) : fd; \
	}

STREAM(fopen)
OPEN(open)
#ifdef __GLIBC__
STREAM(fopen64)
OPEN(open64)
#endif

/* Make and shell globs can cache the directory before any file is opened. */
DIR *opendir(const char *path) {
	DIR *(*next)(const char *) = dlsym(RTLD_NEXT, "opendir");
	if (getenv("DISTX_PROBE_LISTINGS"))
		request(path, 1);
	return next(path);
}
