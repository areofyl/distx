#ifndef DISTX_COMPILER_H
#define DISTX_COMPILER_H

#include <stdbool.h>

struct compilation {
	int src;
	int dst;
};

/* A zero source index means the command needs no C file transfer. */
bool can_distribute(char *args[], int count, struct compilation *compile);
int compile_remote(char *host, char *args[], int count, const struct compilation *compile);

#endif
