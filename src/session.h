#ifndef DISTX_SESSION_H
#define DISTX_SESSION_H

#include <stdbool.h>

int open_workspace(char *host, int manifest, bool discover);
int manage_session(char *host, bool start);
int worker_session(char *host, int count, char **args, int input, int output);

#endif
