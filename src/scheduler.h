#ifndef DISTX_SCHEDULER_H
#define DISTX_SCHEDULER_H

#include <stdbool.h>
#include "scan.h"

enum sync_mode { SYNC_AUTO, SYNC_ON, SYNC_OFF };

int run_job(char *host, char *args[], int count, enum sync_mode sync, struct selection *files);

#endif
