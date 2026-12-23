#ifndef __OpenBSD__
#define _POSIX_C_SOURCE 200809L
#endif

#include "process.h"

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

static bool profile;

void enable_profiling(void) {
	profile = true;
}

bool profiling(void) {
	return profile;
}

double now_ms(void) {
	struct timespec ts;
	clock_gettime(CLOCK_MONOTONIC, &ts);
	return ts.tv_sec * 1000.0 + ts.tv_nsec / 1000000.0;
}

void report_time(const char *stage, double start) {
	fprintf(stderr, "[distx] %s: %.2f ms\n", stage, now_ms() - start);
}

static int run_command(char *args[], int input, int output) {
	pid_t pid = fork();

	if (pid < 0) {
		perror("fork");
		return 1;
	}

	if (pid == 0) {
		if ((input != STDIN_FILENO && dup2(input, STDIN_FILENO) < 0) ||
			(output != STDOUT_FILENO && dup2(output, STDOUT_FILENO) < 0)) {
			perror("dup2");
			_exit(1);
		}
		execvp(args[0], args);
		perror("execvp");
		_exit(1);
	}

	int status;
	if (waitpid(pid, &status, 0) < 0) {
		perror("waitpid");
		return 1;
	}
	return WIFEXITED(status) ? WEXITSTATUS(status) : 128 + WTERMSIG(status);
}

int run_stage(const char *stage, char *args[], int input, int output) {
	if (!profile)
		return run_command(args, input, output);

	double start = now_ms();
	int status = run_command(args, input, output);
	report_time(stage, start);
	return status;
}

int run_ssh(char *host, char *args[], int input, int output) {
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
	char *binary_args[] = {"ssh", "-T", "--", host, command, NULL};
	int status = run_command(output == STDOUT_FILENO ? ssh_args : binary_args, input, output);
	free(command);
	return status;
}
