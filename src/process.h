#ifndef DISTX_PROCESS_H
#define DISTX_PROCESS_H

#include <stdbool.h>

void enable_profiling(void);
bool profiling(void);
double now_ms(void);
void report_time(const char *stage, double start);
int run_stage(const char *stage, char *args[], int input, int output);
int run_ssh(char *host, char *args[], int input, int output);

#endif
