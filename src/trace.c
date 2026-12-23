#ifdef __linux__
#define _GNU_SOURCE
#include "trace.h"

#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <signal.h>
#include <stdio.h>
#include <string.h>
#include <sys/ptrace.h>
#include <linux/ptrace.h>
#include <sys/syscall.h>
#include <sys/uio.h>
#include <sys/wait.h>
#include <unistd.h>

/* Read a path while the calling thread is stopped at syscall entry. */
static int read_path(pid_t pid, unsigned long address, char *path) {
	size_t used = 0;
	while (used < PATH_MAX) {
		struct iovec local = {path + used, PATH_MAX - used};
		struct iovec remote = {(void *)(address + used), local.iov_len};
		ssize_t n = process_vm_readv(pid, &local, 1, &remote, 1, 0);
		if (n < 0)
			return -1;
		if (!n) {
			errno = EIO;
			return -1;
		}
		if (memchr(path + used, 0, n))
			return 0;
		used += n;
	}
	errno = ENAMETOOLONG;
	return -1;
}

static int base_path(pid_t pid, int dirfd, char *path) {
	char link[64];
	if (dirfd == AT_FDCWD)
		snprintf(link, sizeof(link), "/proc/%d/cwd", pid);
	else
		snprintf(link, sizeof(link), "/proc/%d/fd/%d", pid, dirfd);
	ssize_t n = readlink(link, path, PATH_MAX);
	if (n < 0)
		return -1;
	if (n == PATH_MAX) {
		errno = ENAMETOOLONG;
		return -1;
	}
	path[n] = 0;
	return 0;
}

/* Record probes as well as reads. The observer intersects candidates with
 * pre-existing eligible files, so missing and generated paths add nothing. */
static int syscall_input(pid_t pid, input_observer observe, void *context) {
	struct ptrace_syscall_info info;
	if (ptrace(PTRACE_GET_SYSCALL_INFO, pid, sizeof(info), &info) < 0)
		return -1;
	if (info.op != PTRACE_SYSCALL_INFO_ENTRY)
		return 0;
	int dirfd = AT_FDCWD;
	unsigned long address;
	switch (info.entry.nr) {
#ifdef SYS_stat
	case SYS_stat:
#endif
#ifdef SYS_lstat
	case SYS_lstat:
#endif
#ifdef SYS_access
	case SYS_access:
#endif
#ifdef SYS_open
	case SYS_open:
#endif
#ifdef SYS_readlink
	case SYS_readlink:
#endif
	case SYS_execve:
		address = info.entry.args[0];
		break;
#ifdef SYS_newfstatat
	case SYS_newfstatat:
#endif
#ifdef SYS_fstatat64
	case SYS_fstatat64:
#endif
#ifdef SYS_openat2
	case SYS_openat2:
#endif
#ifdef SYS_faccessat2
	case SYS_faccessat2:
#endif
	case SYS_statx:
	case SYS_faccessat:
	case SYS_openat:
	case SYS_execveat:
	case SYS_readlinkat:
		dirfd = (int)info.entry.args[0];
		address = info.entry.args[1];
		break;
	default:
		return 0;
	}

	char path[PATH_MAX], base[PATH_MAX], full[2 * PATH_MAX];
	if (!address)
		return 0;
	if (read_path(pid, address, path))
		return -1;
	if (path[0] == '/') {
		observe(context, path);
	} else if (*path) {
		if (base_path(pid, dirfd, base))
			return -1;
		if (*base != '/')
			return 0;
		snprintf(full, sizeof(full), "%s/%s", base, path);
		observe(context, full);
	}
	return 0;
}

/* Fork, clone and exec events are synthetic. Forward real signals unchanged,
 * including the SIGCHLD notifications used by parallel build tools. */
static int follow(pid_t root, input_observer observe, void *context) {
	int result = -1;
	for (;;) {
		int status;
		pid_t pid = waitpid(-1, &status, __WALL);
		if (pid < 0) {
			if (errno == EINTR)
				continue;
			return errno == ECHILD ? result : -1;
		}
		if (!WIFSTOPPED(status)) {
			if (pid == root)
				result = WIFEXITED(status) ? WEXITSTATUS(status) : 128 + WTERMSIG(status);
			continue;
		}

		int sig = WSTOPSIG(status);
		unsigned event = (unsigned)status >> 16;
		int request = PTRACE_SYSCALL;
		if (sig == (SIGTRAP | 0x80)) {
			if (syscall_input(pid, observe, context) < 0 && errno != ESRCH)
				return -1;
			sig = 0;
		} else if (event) {
			if (event == PTRACE_EVENT_STOP && sig != SIGTRAP)
				request = PTRACE_LISTEN;
			sig = 0;
		}
		if (ptrace(request, pid, 0, sig) < 0 && errno != ESRCH)
			return -1;
	}
}

int trace_inputs(char *command[], input_observer observe, void *context) {
	/* Gate exec until tracing is active. On setup failure the build never runs.
	 * SEIZE distinguishes the initial stop of a new child from a real SIGSTOP. */
	int gate[2];
	if (pipe2(gate, O_CLOEXEC))
		return -1;
	pid_t child = fork();
	if (child == 0) {
		close(gate[1]);
		char start;
		if (read(gate[0], &start, 1) != 1)
			_exit(1);
		close(gate[0]);
		execvp(command[0], command);
		perror(command[0]);
		_exit(127);
	}
	close(gate[0]);
	unsigned long options = PTRACE_O_TRACESYSGOOD | PTRACE_O_TRACEFORK |
		PTRACE_O_TRACEVFORK | PTRACE_O_TRACECLONE | PTRACE_O_TRACEEXEC | PTRACE_O_EXITKILL;
	if (child < 0 || ptrace(PTRACE_SEIZE, child, 0, options) < 0 ||
			ptrace(PTRACE_INTERRUPT, child, 0, 0) < 0 || write(gate[1], "x", 1) != 1) {
		int saved = errno;
		close(gate[1]);
		if (child > 0) {
			kill(child, SIGKILL);
			waitpid(child, NULL, 0);
		}
		errno = saved;
		return -1;
	}
	close(gate[1]);
	return follow(child, observe, context);
}
#endif
