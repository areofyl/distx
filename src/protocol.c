#ifndef __OpenBSD__
#define _POSIX_C_SOURCE 200809L
#endif

#include "protocol.h"

#include <arpa/inet.h>
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

bool exchange(int request, int response, const char *command, const char *expected) {
	size_t length = strlen(command);
	if (write(request, command, length) != (ssize_t)length) {
		perror("worker request");
		return false;
	}
	for (const char *p = expected; *p; p++) {
		char c;
		if (read(response, &c, 1) != 1 || c != *p) {
			fprintf(stderr, "[distx] Missing or invalid worker response, expected %s", expected);
			return false;
		}
	}
	return true;
}

static bool write_all(int fd, const void *data, size_t length) {
	const char *p = data;
	while (length) {
		ssize_t n = write(fd, p, length);
		if (n < 0 && errno == EINTR)
			continue;
		if (n <= 0)
			return false;
		p += n;
		length -= n;
	}
	return true;
}

static bool send_input(int fd, int input) {
	char buffer[INPUT_CHUNK];
	for (;;) {
		ssize_t n = read(input, buffer, sizeof(buffer));
		if (n < 0 && errno == EINTR)
			continue;
		if (n < 0) {
			perror("stdin");
			return false;
		}
		uint16_t size = htons((uint16_t)n);
		if (!write_all(fd, &size, sizeof(size)) || !write_all(fd, buffer, n))
			return false;
		if (!n)
			return true;
	}
}

bool execute_request(int channel, char **args, int input, int output, int *result) {
	size_t length = 0;
	for (int i = 0; args[i]; i++)
		length += strlen(args[i]) + 1;
	if (length > MAX_REQUEST) {
		fprintf(stderr, "Command arguments too large\n");
		return false;
	}
	char header[64];
	bool with_input = !isatty(input);
	snprintf(header, sizeof(header), "%s %zu\n", with_input ? "EXECI" : "EXECV", length);
	if (!exchange(channel, channel, header, "READY\n"))
		return false;
	for (int i = 0; args[i]; i++) {
		if (!write_all(channel, args[i], strlen(args[i]) + 1))
			return false;
	}
	if (with_input && !send_input(channel, input))
		return false;

	for (;;) {
		size_t i = 0;
		do {
			if (i == sizeof(header) - 1 || read(channel, &header[i], 1) != 1)
				return false;
		} while (header[i++] != '\n');
		header[i - 1] = '\0';
		bool diagnostic = !strncmp(header, "DIAG ", 5);
		int stream = diagnostic ? STDERR_FILENO : output;
		if (!diagnostic && strncmp(header, "DATA ", 5) && strncmp(header, "EXIT ", 5))
			return false;
		char *end;
		unsigned long value = strtoul(header + 5, &end, 10);
		if (*end || end == header + 5)
			return false;
		if (header[0] == 'E') {
			if (value > 255)
				return false;
			*result = value;
			return true;
		}
		char buffer[8192];
		if (!value || value > sizeof(buffer))
			return false;
		while (value) {
			ssize_t n = read(channel, buffer, value);
			if (n <= 0 || !write_all(stream, buffer, n))
				return false;
			value -= n;
		}
	}
}
