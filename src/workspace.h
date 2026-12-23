#ifndef DISTX_WORKSPACE_H
#define DISTX_WORKSPACE_H

#include "scan.h"
#include "../build/config.h"

/* Only reuse a local helper that has the same workspace protocol and adapters. */
#define WORKSPACE_REQUEST (DISTX_ADAPTERS ? 'Y' : 'Z')

/* Keep these bits in sync with workspace() in sync.py. */
enum workspace_flags {
	WORKSPACE_VERBOSE = 1,
	WORKSPACE_PROFILE = 2,
	WORKSPACE_REUSE = 4,
	WORKSPACE_DISCOVER = 8,
	WORKSPACE_AUTO_OUTPUTS = 16,
	WORKSPACE_GENERIC = 32
};

_Noreturn void exec_workspace_worker(char *host);
int run_workspace(char *host, char *args[], unsigned flags, char *output, struct selection *files);
int manage_workspaces(char *args[]);
int preview_workspace(const char *directory, struct selection *files);

#endif
