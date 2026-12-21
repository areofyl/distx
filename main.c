#include <stdio.h>
#include <stdlib.h>
#include <string.h>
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

int main(int argc, char *argv[]) {
	if (argc == 2 && strcmp(argv[1], "--help") == 0) {
		puts("Usage: distx run [--host <host>] <command> [args...]\n"
			"\nCommands:\n"
			"  run        Execute a command\n"
			"\nOptions:\n"
			"  --host <host>  Run the command over SSH\n"
			"  --help         Show help\n"
			"  --version      Show version\n"
			"\nEnvironment:\n"
			"  DISTX_HOST     Default SSH host unless --host is given\n"
			"  DISTX_HOSTS    Use the first whitespace-separated host if DISTX_HOST is empty or unset");
		return 0;
	}

	if (argc == 2 && strcmp(argv[1], "--version") == 0) {
		puts("distx 0.0.1");
		return 0;
	}

	if (argc < 3 || strcmp(argv[1], "run") != 0) {
		fprintf(stderr, "Usage: %s run [--host <host>] <command> [args...]\n", argv[0]);
		return 1;
	}

	if (strcmp(argv[2], "--host") == 0) {
		if (argc < 5 || argv[3][0] == '\0' || argv[3][0] == '-') {
			fprintf(stderr, "Usage: %s run --host <host> <command> [args...]\n", argv[0]);
			return 1;
		}
		return run_remote(argv[3], &argv[4]);
	}

	char *host = getenv("DISTX_HOST");
	if (host && *host) {
		if (*host == '-') {
			fprintf(stderr, "Invalid DISTX_HOST: host cannot start with '-'\n");
			return 1;
		}
		return run_remote(host, &argv[2]);
	}

	const char *hosts = getenv("DISTX_HOSTS");
	if (!hosts)
		return run_command(&argv[2]);

	const char *whitespace = " \t\n\r\v\f";
	hosts += strspn(hosts, whitespace);
	if (!*hosts)
		return run_command(&argv[2]);
	if (*hosts == '-') {
		fprintf(stderr, "Invalid DISTX_HOSTS: host cannot start with '-'\n");
		return 1;
	}

	size_t length = strcspn(hosts, whitespace);
	host = malloc(length + 1);
	if (!host) {
		perror("malloc");
		return 1;
	}
	memcpy(host, hosts, length);
	host[length] = '\0';
	int status = run_remote(host, &argv[2]);
	free(host);
	return status;
}
