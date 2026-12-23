#ifndef __OpenBSD__
#define _POSIX_C_SOURCE 200809L
#endif

#include "protocol.h"

#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/wait.h>
#include <unistd.h>

/* Keep command stdin separate from the worker's control channel. */
static int worker_exec(char **args, bool framed, bool separate_errors, int input) {
	int output[2];
	if (pipe(output) < 0) {
		perror("pipe");
		return 1;
	}
	int errors[2] = {-1, -1};
	if (separate_errors && pipe(errors) < 0) {
		perror("pipe");
		close(output[0]);
		close(output[1]);
		return 1;
	}
	pid_t pid = fork();
	if (pid == 0) {
		close(output[0]);
		if (input < 0)
			input = open("/dev/null", O_RDONLY);
		if (input < 0 || dup2(input, STDIN_FILENO) < 0 || dup2(output[1], STDOUT_FILENO) < 0) {
			perror("worker redirection");
			_exit(1);
		}
		close(input);
		close(output[1]);
		if (separate_errors) {
			close(errors[0]);
			if (dup2(errors[1], STDERR_FILENO) < 0)
				_exit(1);
			close(errors[1]);
		}
		execvp(args[0], args);
		perror(args[0]);
		_exit(127);
	}
	close(output[1]);
	if (separate_errors)
		close(errors[1]);
	if (pid < 0) {
		perror("fork");
		close(output[0]);
		if (separate_errors)
			close(errors[0]);
		return 1;
	}

	/* The original SSH client's stderr is no longer attached in a session. */
	struct pollfd streams[] = {{output[0], POLLIN, 0}, {errors[0], POLLIN, 0}};
	int active = separate_errors ? 2 : 1;
	while (active) {
		if (poll(streams, 2, -1) < 0) {
			if (errno == EINTR)
				continue;
			return 1;
		}
		for (int i = 0; i < 2; i++) {
			if (!streams[i].revents)
				continue;
			char buffer[8192];
			ssize_t n = read(streams[i].fd, buffer, sizeof(buffer));
			if (n <= 0) {
				close(streams[i].fd);
				streams[i].fd = -1;
				active--;
				continue;
			}
			if (framed)
				printf("%s %zd\n", i ? "DIAG" : "DATA", n);
			if (fwrite(buffer, 1, n, stdout) != (size_t)n || fflush(stdout) == EOF)
				return 1;
		}
	}
	int status;
	if (waitpid(pid, &status, 0) < 0)
		return 1;
	return WIFEXITED(status) ? WEXITSTATUS(status) : 128 + WTERMSIG(status);
}

/* EXECI adds binary chunks with 16-bit network-order lengths, ending in zero.
 * Spool before executing so an early exit cannot desynchronize the session. */
static bool receive_input(FILE **input) {
	char buffer[INPUT_CHUNK];
	for (;;) {
		uint16_t size;
		if (fread(&size, sizeof(size), 1, stdin) != 1)
			return false;
		size_t n = ntohs(size);
		if (!n)
			return !*input || fseek(*input, 0, SEEK_SET) == 0;
		if (n > sizeof(buffer) || fread(buffer, 1, n, stdin) != n)
			return false;
		if (!*input)
			*input = tmpfile();
		if (!*input || fwrite(buffer, 1, n, *input) != n) {
			perror("worker stdin");
			return false;
		}
	}
}

/* EXECV carries NUL-terminated arguments. No shell expansion or quoting. */
static bool worker_execv(const char *size, bool session, bool with_input) {
	char *end;
	unsigned long length = strtoul(size, &end, 10);
	if (*end || !length || length > MAX_REQUEST)
		return false;
	char *data = malloc(length);
	if (!data)
		return false;
	FILE *input = NULL;
	bool ok = false;
	if (puts("READY") == EOF || fflush(stdout) == EOF ||
		fread(data, 1, length, stdin) != length || data[length - 1] != '\0')
		goto done;
	if (with_input && !receive_input(&input))
		goto done;

	size_t count = 0;
	for (size_t i = 0; i < length; i++)
		count += data[i] == '\0';
	char **args = calloc(count + 1, sizeof(*args));
	if (!args)
		goto done;
	char *next = data;
	for (size_t i = 0; i < count; i++) {
		args[i] = next;
		next += strlen(next) + 1;
	}
	printf("EXIT %d\n", worker_exec(args, true, session, input ? fileno(input) : -1));
	free(args);
	ok = true;
done:
	if (input)
		fclose(input);
	free(data);
	return ok;
}

int run_worker(void) {
	bool session = false;
	char line[4096];
	while (fgets(line, sizeof(line), stdin)) {
		char *newline = strchr(line, '\n');
		if (!newline) {
			int c;
			while ((c = getchar()) != EOF && c != '\n')
				;
			line[0] = '\0';
		} else {
			if (newline > line && newline[-1] == '\r')
				newline--;
			*newline = '\0';
		}

		if (!strcmp(line, "QUIT")) {
			puts("BYE");
			return fflush(stdout) == EOF;
		} else if (!strcmp(line, "SESSION")) {
			session = true;
			puts("READY");
		} else if (!strcmp(line, "PING")) {
			puts("PONG");
		} else if (!strncmp(line, "EXECV ", 6) || !strncmp(line, "EXECI ", 6)) {
			if (!worker_execv(line + 6, session, line[4] == 'I'))
				return 1;
		} else if (!strncmp(line, "EXEC ", 5)) {
			char *args[2049];
			size_t count = 0;
			for (char *word = strtok(line + 5, " \t"); word; word = strtok(NULL, " \t"))
				args[count++] = word;
			args[count] = NULL;
			if (count)
				printf("EXIT %d\n", worker_exec(args, false, false, -1));
			else
				puts("ERR missing command");
		} else {
			puts("ERR unknown request");
		}
		if (fflush(stdout) == EOF)
			return 1;
	}
	return ferror(stdin) ? 1 : 0;
}

#ifdef DISTX_STANDALONE_WORKER
int main(void) {
	return run_worker();
}
#endif
