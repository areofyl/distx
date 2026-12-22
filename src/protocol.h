#ifndef DISTX_PROTOCOL_H
#define DISTX_PROTOCOL_H

#include <stdbool.h>

#define MAX_REQUEST (1024 * 1024)
#define INPUT_CHUNK 16384

int run_worker(void);
bool exchange(int request, int response, const char *command, const char *expected);
bool execute_request(int channel, char **args, int input, int output, int *result);

#endif
