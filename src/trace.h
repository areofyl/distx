#ifndef DISTX_TRACE_H
#define DISTX_TRACE_H

/* Observe the command's Linux process tree. Paths are borrowed for one call. */
typedef void (*input_observer)(void *context, const char *path);
int trace_inputs(char *command[], input_observer observe, void *context);

#endif
