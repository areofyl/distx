#ifndef DISTX_HOOKS_H
#define DISTX_HOOKS_H

#include <stdbool.h>
#include "../build/config.h"

/* An empty plan runs the original command on the selected host. */
struct command_plan {
	bool workspace;
	bool prefer_local;
	int input, output;
	int (*execute)(char *host, char *args[], int count, const struct command_plan *plan);
};

struct tool_hooks {
	/* Return -1 when the invocation belongs to the regular CLI. */
	int (*wrap)(int count, char *args[]);
	struct command_plan (*plan)(char *args[], int count);
	bool (*generated)(const char *name, bool directory);
	int (*compiled)(int fd);
	const char *help;
};

#if DISTX_ADAPTERS
extern const struct tool_hooks tools;
#else
static const struct tool_hooks tools = {0};
#endif

#endif
