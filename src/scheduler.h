#ifndef DISTX_SCHEDULER_H
#define DISTX_SCHEDULER_H

#include <stdbool.h>

int run_job(char *host, char *args[], int count, bool verbose);

#endif
