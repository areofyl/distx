#ifndef DISTX_WORKSPACE_H
#define DISTX_WORKSPACE_H

#include "scan.h"
#include "../build/config.h"

/* Only reuse a local helper that has the same workspace protocol and adapters. */
#define WORKSPACE_REQUEST (DISTX_ADAPTERS ? 'g' : 'h')

_Noreturn void exec_workspace_worker(char *host);
int run_workspace(char *host, char *args[], struct selection *files);
int manage_workspaces(char *args[]);
int preview_workspace(const char *directory, struct selection *files, bool print0);
#ifdef __linux__
int record_inputs(char *args[]);
#endif

#endif
