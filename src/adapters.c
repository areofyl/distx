#include "adapters.h"

#include <string.h>

/* Convenience defaults for run. Explicit sync modes and generic commands
 * never consult this list. */
bool auto_sync(char *args[]) {
	const char *tool = strrchr(args[0], '/');
	tool = tool ? tool + 1 : args[0];
	if (!strcmp(tool, "make") || !strcmp(tool, "gmake") || !strcmp(tool, "ninja"))
		return true;
	if (!args[1])
		return false;
	bool build = !strcmp(args[1], "build") || !strcmp(args[1], "test");
	if (!strcmp(tool, "cargo"))
		return build || !strcmp(args[1], "check") || !strcmp(args[1], "run");
	return !strcmp(tool, "go") && build;
}
