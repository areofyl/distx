#ifndef DISTX_SCAN_H
#define DISTX_SCAN_H

#include <stdio.h>

/* A NULL manifest prints the dry-run preview. */
int scan_workspace(const char *directory, FILE *manifest);

#endif
