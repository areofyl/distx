#ifndef DISTX_WORKSPACE_H
#define DISTX_WORKSPACE_H

#include <stdbool.h>

_Noreturn void exec_workspace_worker(char *host);
int run_workspace(char *host, char *args[], bool verbose, char *output, bool reuse);
int preview_workspace(const char *directory);

#endif
