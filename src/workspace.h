#ifndef DISTX_WORKSPACE_H
#define DISTX_WORKSPACE_H

#include <stdbool.h>

int run_workspace(char *host, char *args[], bool verbose, char *output);
int preview_workspace(const char *directory);

#endif
