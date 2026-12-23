#ifndef DISTX_SCHEDULER_H
#define DISTX_SCHEDULER_H

#include <stdbool.h>
#include "scan.h"

enum sync_mode { SYNC_AUTO, SYNC_ON, SYNC_OFF, SYNC_DISCOVER, SYNC_BUILD };

int run_job(char *host, char *args[], int count, unsigned flags, enum sync_mode sync, char *output,
		struct selection *files);

#endif
