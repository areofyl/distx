#ifndef __OpenBSD__
#define _POSIX_C_SOURCE 200809L
#endif

#include "session.h"
#include "process.h"
#include "protocol.h"
#include "workspace.h"

#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <poll.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <unistd.h>

static pid_t start_worker(char *host, int *channel, int listener, int ready, bool workspace) {
	int pair[2];
	if (socketpair(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0, pair) < 0) {
		perror("socketpair");
		return -1;
	}
	pid_t pid = fork();
	if (pid == 0) {
		close(pair[0]);
		if (listener >= 0) {
			close(listener);
			close(ready);
		}
		if (dup2(pair[1], STDIN_FILENO) < 0 || dup2(pair[1], STDOUT_FILENO) < 0)
			_exit(1);
		close(pair[1]);
		if (workspace)
			exec_workspace_worker(host);
		if (!strcmp(host, "localhost"))
			_exit(run_worker());
		execlp("ssh", "ssh", "-T", "--", host,
			"if command -v distx-worker >/dev/null; then exec distx-worker; "
			"elif command -v distx >/dev/null; then exec distx worker; "
			"elif [ -x \"$HOME/.local/bin/distx-worker\" ]; then exec \"$HOME/.local/bin/distx-worker\"; "
			"else exec \"$HOME/.local/bin/distx\" worker; fi", (char *)NULL);
		perror("ssh");
		_exit(1);
	}
	close(pair[1]);
	if (pid < 0) {
		perror("fork");
		close(pair[0]);
		return -1;
	}
	*channel = pair[0];
	return pid;
}

static bool session_address(char *host, struct sockaddr_un *addr, bool create) {
	const char *home = getenv("HOME");
	if (!home || !*home || strchr(host, '/')) {
		errno = EINVAL;
		return false;
	}
	char dir[PATH_MAX];
	if (snprintf(dir, sizeof(dir), "%s/.distx", home) >= PATH_MAX) {
		errno = ENAMETOOLONG;
		return false;
	}
	if (create && mkdir(dir, 0700) < 0 && errno != EEXIST)
		return false;
	struct stat st;
	if (lstat(dir, &st) < 0)
		return false;
	if (!S_ISDIR(st.st_mode) || st.st_uid != geteuid() || (st.st_mode & 077)) {
		errno = EACCES;
		return false;
	}
	addr->sun_family = AF_UNIX;
	int n = snprintf(addr->sun_path, sizeof(addr->sun_path), "%s/%s.sock", dir, host);
	if (n < 0 || (size_t)n >= sizeof(addr->sun_path)) {
		errno = ENAMETOOLONG;
		return false;
	}
	return true;
}

static int open_session(const struct sockaddr_un *addr) {
	int fd = socket(AF_UNIX, SOCK_STREAM, 0);
	if (fd < 0)
		return -1;
	if (connect(fd, (const struct sockaddr *)addr, sizeof(*addr)) < 0) {
		int error = errno;
		close(fd);
		errno = error;
		return -1;
	}
	return fd;
}

/* Lend the worker socket to exactly one client until it acknowledges completion. */
static int pass_channel(int client, int channel) {
	char tag = 'W';
	struct iovec data = {&tag, 1};
	union {
		struct cmsghdr align;
		char bytes[CMSG_SPACE(sizeof(int))];
	} control = {0};
	struct msghdr msg = {0};
	msg.msg_iov = &data;
	msg.msg_iovlen = 1;
	msg.msg_control = control.bytes;
	msg.msg_controllen = sizeof(control.bytes);
	struct cmsghdr *header = CMSG_FIRSTHDR(&msg);
	if (channel >= 0) {
		header->cmsg_level = SOL_SOCKET;
		header->cmsg_type = SCM_RIGHTS;
		header->cmsg_len = CMSG_LEN(sizeof(int));
		memcpy(CMSG_DATA(header), &channel, sizeof(channel));
		return sendmsg(client, &msg, 0) == 1 ? channel : -1;
	}
	if (recvmsg(client, &msg, 0) != 1 || tag != 'W')
		return -1;
	header = CMSG_FIRSTHDR(&msg);
	if (!header || header->cmsg_level != SOL_SOCKET || header->cmsg_type != SCM_RIGHTS ||
		header->cmsg_len != CMSG_LEN(sizeof(int)))
		return -1;
	memcpy(&channel, CMSG_DATA(header), sizeof(channel));
	return channel;
}

/* The local helper reads the caller's descriptors from this private socket.
 * Only a missing session or an older broker may fall back to one-shot SSH. */
int open_workspace(char *host, int manifest, char request) {
	struct sockaddr_un addr = {0};
	if (!session_address(host, &addr, false))
		return -1;
	int fd = open_session(&addr);
	if (fd < 0)
		return -1;
	signal(SIGPIPE, SIG_IGN);
	char reply;
	/* Require a broker that understands the selected build mode. */
	if (write(fd, &request, 1) != 1 || read(fd, &reply, 1) != 1 || reply != 'W') {
		close(fd);
		return -1;
	}
	int files[] = {STDIN_FILENO, STDOUT_FILENO, STDERR_FILENO, manifest};
	for (size_t i = 0; i < sizeof(files) / sizeof(*files); i++) {
		if (pass_channel(fd, files[i]) < 0) {
			close(fd);
			return -2;
		}
	}
	return fd;
}

static void stop_workspace(int *channel, pid_t pid) {
	if (*channel < 0)
		return;
	close(*channel);
	*channel = -1;
	waitpid(pid, NULL, 0);
}

static void serve_session(char *host, int listener, const char *path, int ready) {
	int channel;
	pid_t worker = start_worker(host, &channel, listener, ready, false);
	if (worker < 0)
		_exit(1);
	signal(SIGPIPE, SIG_IGN);
	bool running = exchange(channel, channel, "SESSION\n", "READY\n");
	if (running)
		running = write(ready, "Y", 1) == 1;
	close(ready);

	int workspace = -1, disconnect = -1;
	pid_t helper = -1;
	while (running) {
		struct pollfd fds[] = {
			{listener, POLLIN, 0}, {channel, POLLIN, 0}, {workspace, POLLIN, 0}
		};
		if (poll(fds, 3, -1) < 0 || fds[1].revents)
			break;
		if (fds[2].revents) {
			stop_workspace(&workspace, helper);
			continue;
		}
		int client = accept(listener, NULL, NULL);
		if (client < 0)
			break;
		char op;
		if (read(client, &op, 1) == 1) {
			if (op == 'D') {
				disconnect = client;
				break;
			}
			if (op == WORKSPACE_REQUEST) {
				if (workspace < 0)
					helper = start_worker(host, &workspace, listener, client, true);
				if (workspace >= 0 && (pass_channel(workspace, client) < 0 ||
					read(workspace, &op, 1) != 1 || op != 'K'))
					stop_workspace(&workspace, helper);
			} else if (op == 'B' && pass_channel(client, channel) >= 0) {
				/* An interrupted client may leave a partial reply. Retire that session. */
				running = read(client, &op, 1) == 1 && op == 'K';
			}
		}
		close(client);
	}

	unlink(path);
	close(listener);
	stop_workspace(&workspace, helper);
	bool clean = disconnect >= 0 && exchange(channel, channel, "QUIT\n", "BYE\n");
	close(channel);
	waitpid(worker, NULL, 0);
	if (clean)
		clean = write(disconnect, "Y", 1) == 1;
	_exit(clean ? 0 : 1);
}

int manage_session(char *host, bool start) {
	struct sockaddr_un addr = {0};
	if (!session_address(host, &addr, start)) {
		perror("session path");
		return 1;
	}
	int fd = open_session(&addr);
	if (fd >= 0) {
		if (start) {
			close(fd);
			printf("[distx] Already connected to %s\n", host);
			return 0;
		}
		signal(SIGPIPE, SIG_IGN);
		bool ok = exchange(fd, fd, "D", "Y");
		close(fd);
		if (ok)
			printf("[distx] Disconnected from %s\n", host);
		return ok ? 0 : 1;
	}
	if (!start) {
		fprintf(stderr, "[distx] No session for %s\n", host);
		return 1;
	}
	if (errno == ECONNREFUSED) {
		struct stat st;
		if (lstat(addr.sun_path, &st) == 0 && S_ISSOCK(st.st_mode))
			unlink(addr.sun_path);
	}
	int listener = socket(AF_UNIX, SOCK_STREAM, 0);
	if (listener < 0 || bind(listener, (struct sockaddr *)&addr, sizeof(addr)) < 0) {
		perror("session socket");
		return 1;
	}
	int ready[2];
	if (listen(listener, 32) < 0 || pipe(ready) < 0) {
		perror("session setup");
		unlink(addr.sun_path);
		return 1;
	}
	pid_t pid = fork();
	if (pid == 0) {
		close(ready[0]);
		if (setsid() < 0)
			_exit(1);
		int nullfd = open("/dev/null", O_RDWR);
		for (int i = 0; i <= 2; i++) {
			if (dup2(nullfd, i) < 0)
				_exit(1);
		}
		close(nullfd);
		serve_session(host, listener, addr.sun_path, ready[1]);
	}
	close(listener);
	close(ready[1]);
	char reply;
	if (pid < 0 || read(ready[0], &reply, 1) != 1) {
		unlink(addr.sun_path);
		fprintf(stderr, "[distx] Could not start session. Check SSH and update the worker on %s.\n", host);
		return 1;
	}
	close(ready[0]);
	printf("[distx] Connected to %s\n", host);
	return 0;
}

int worker_session(char *host, int count, char **args, int input, int output) {
	struct sockaddr_un addr = {0};
	int client = session_address(host, &addr, false) ? open_session(&addr) : -1;
	/* Only fall back before sending a request. Never retry an in-flight job. */
	if (output != STDOUT_FILENO) {
		if (profiling())
			fprintf(stderr, "[distx] Transport: %s\n", client >= 0 ? "persistent worker" : "SSH");
		if (client < 0)
			return run_ssh(host, args, input, output);
	}

	int channel;
	pid_t pid = -1;
	if (client >= 0) {
		signal(SIGPIPE, SIG_IGN);
		if (write(client, "B", 1) != 1 || (channel = pass_channel(client, -1)) < 0) {
			fprintf(stderr, "[distx] Session unavailable for %s\n", host);
			return 1;
		}
	} else {
		pid = start_worker(host, &channel, -1, -1, false);
		if (pid < 0)
			return 1;
		signal(SIGPIPE, SIG_IGN);
	}

	int result = 0;
	bool ok = true;
	if (args) {
		ok = execute_request(channel, args, input, output, &result);
		if (!ok)
			fprintf(stderr, "[distx] Worker execution failed. Check the worker version.\n");
	}
	for (int i = 0; i < count; i++) {
		double start = now_ms();
		ok = exchange(channel, channel, "PING\n", "PONG\n");
		if (!ok)
			break;
		double elapsed = now_ms() - start;
		if (!i)
			printf("[distx] Connected to %s\n", host);
		printf("[distx] PONG %.2f ms%s\n", elapsed, !i && client < 0 ? " (includes startup)" : "");
		fflush(stdout);
	}
	if (client >= 0) {
		close(channel);
		/* The job already finished. A lost acknowledgement retires the
		 * session, but must not change the command's exit status. */
		if (ok && write(client, "K", 1) != 1)
			fprintf(stderr, "[distx] Session closed after completing the job on %s\n", host);
		close(client);
		return ok ? result : 1;
	}
	if (ok)
		ok = exchange(channel, channel, "QUIT\n", "BYE\n");
	close(channel);
	int status;
	if (waitpid(pid, &status, 0) < 0) {
		perror("waitpid");
		return 1;
	}
	if (WIFEXITED(status) && WEXITSTATUS(status))
		return WEXITSTATUS(status);
	return ok && WIFEXITED(status) ? result : 1;
}
