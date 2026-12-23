#ifndef DISTX_HOOKS_H
#define DISTX_HOOKS_H

#include <stdbool.h>

/* An empty plan runs the original command on the selected host. */
struct command_plan {
	bool workspace;
	bool prefer_local;
	int input, output;
	int (*execute)(char *host, char *args[], int count, const struct command_plan *plan);
};

struct tool_hooks {
	struct command_plan (*plan)(char *args[], int count);
	bool (*generated)(const char *name, bool directory);
	const char *help;
};

extern const struct tool_hooks tools;

#endif
