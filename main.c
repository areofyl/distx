#define _POSIX_C_SOURCE 200809L
#include <fcntl.h>
#include <limits.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/wait.h>
#include <unistd.h>

static int run_command(char *args[]) {
	pid_t pid = fork();

	if (pid < 0) {
		perror("fork");
		return 1;
	}

	if (pid == 0) {
		execvp(args[0], args);
		perror("execvp");
		_exit(1);
	}

	int status;
	if (waitpid(pid, &status, 0) < 0) {
		perror("waitpid");
		return 1;
	}
	return WIFEXITED(status) ? WEXITSTATUS(status) : 1;
}

static int run_remote(char *host, char *args[]) {
	/* SSH sends one command string to the remote shell. Quote each argument. */
	size_t size = 0;
	for (int i = 0; args[i]; i++) {
		size += 4 * strlen(args[i]) + 3;
	}

	char *command = malloc(size);
	if (!command) {
		perror("malloc");
		return 1;
	}

	char *out = command;
	for (int i = 0; args[i]; i++) {
		if (i > 0)
			*out++ = ' ';
		*out++ = '\'';
		for (const char *p = args[i]; *p; p++) {
			if (*p == '\'') {
				memcpy(out, "'\\''", 4);
				out += 4;
			} else {
				*out++ = *p;
			}
		}
		*out++ = '\'';
	}
	*out = '\0';

	char *ssh_args[] = {"ssh", "--", host, command, NULL};
	int status = run_command(ssh_args);
	free(command);
	return status;
}

static int run_on_host(char *host, char *args[], bool verbose) {
	if (verbose)
		fprintf(stderr, "[distx] Executing on %s\n", host);
	if (strcmp(host, "localhost") == 0)
		return run_command(args);
	return run_remote(host, args);
}

/* Share the next slot across invocations, locking only while picking a host. */
static int next_slot(const char *hosts, int count) {
	if (count == 1)
		return 0;

	const char *dir = getenv("XDG_RUNTIME_DIR");
	if (!dir || !*dir)
		dir = getenv("HOME");
	if (!dir || !*dir) {
		fprintf(stderr, "Set XDG_RUNTIME_DIR or HOME for host rotation\n");
		return -1;
	}

	unsigned long key = 5381;
	for (const unsigned char *p = (const unsigned char *)hosts; *p; p++)
		key = key * 33 + *p;

	char path[PATH_MAX];
	int length = snprintf(path, sizeof(path), "%s/.distx-%lx", dir, key);
	if (length < 0 || length >= PATH_MAX) {
		fprintf(stderr, "Host rotation path too long\n");
		return -1;
	}

	int fd = open(path, O_RDWR | O_CREAT | O_NOFOLLOW, 0600);
	if (fd < 0) {
		perror(path);
		return -1;
	}

	unsigned int slot = 0;
	if (flock(fd, LOCK_EX) < 0 || read(fd, &slot, sizeof(slot)) < 0) {
		perror(path);
		close(fd);
		return -1;
	}
	slot %= count;
	unsigned int next = (slot + 1) % count;
	if (pwrite(fd, &next, sizeof(next), 0) != sizeof(next)) {
		perror(path);
		close(fd);
		return -1;
	}
	close(fd);
	return slot;
}

static int run_from_hosts(const char *hosts, char *args[], bool verbose) {
	if (!hosts)
		return run_on_host("localhost", args, verbose);

	const char *whitespace = " \t\n\r\v\f";
	int count = 0;
	const char *p = hosts + strspn(hosts, whitespace);
	while (*p) {
		if (*p == '-') {
			fprintf(stderr, "Invalid DISTX_HOSTS: host cannot start with '-'\n");
			return 1;
		}
		count++;
		p += strcspn(p, whitespace);
		p += strspn(p, whitespace);
	}
	if (!count)
		return run_on_host("localhost", args, verbose);

	int slot = next_slot(hosts, count);
	if (slot < 0)
		return 1;

	char *list = strdup(hosts);
	if (!list) {
		perror("strdup");
		return 1;
	}
	char *host = strtok(list, whitespace);
	for (int i = 0; i < slot; i++)
		host = strtok(NULL, whitespace);

	int status = run_on_host(host, args, verbose);
	free(list);
	return status;
}

static int usage(const char *program) {
	fprintf(stderr, "Usage: %s run [--verbose] [--host <host>] <command> [args...]\n", program);
	return 1;
}

int main(int argc, char *argv[]) {
	if (argc == 2 && strcmp(argv[1], "--help") == 0) {
		puts("Usage: distx run [--verbose] [--host <host>] <command> [args...]\n"
			"\nCommands:\n"
			"  run        Execute a command\n"
			"\nOptions:\n"
			"  --host <host>  Run via SSH or use localhost to run locally\n"
			"  --verbose      Print the selected host to stderr\n"
			"  --help         Show help\n"
			"  --version      Show version\n"
			"\nEnvironment:\n"
			"  DISTX_HOST     Default host unless --host is given\n"
			"  DISTX_HOSTS    Rotate through hosts if DISTX_HOST is empty or unset\n"
			"                 Example: DISTX_HOSTS=\"foo localhost\"");
		return 0;
	}

	if (argc == 2 && strcmp(argv[1], "--version") == 0) {
		puts("distx 0.0.1");
		return 0;
	}

	if (argc < 3 || strcmp(argv[1], "run") != 0)
		return usage(argv[0]);

	bool verbose = false;
	char *host = NULL;
	int i = 2;
	while (i < argc) {
		if (strcmp(argv[i], "--verbose") == 0) {
			verbose = true;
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
	if (i == argc)
		return usage(argv[0]);

	if (!host)
		host = getenv("DISTX_HOST");
	if (host && *host) {
		if (*host == '-') {
			fprintf(stderr, "Invalid DISTX_HOST: host cannot start with '-'\n");
			return 1;
		}
		return run_on_host(host, &argv[i], verbose);
	}

	return run_from_hosts(getenv("DISTX_HOSTS"), &argv[i], verbose);
}
