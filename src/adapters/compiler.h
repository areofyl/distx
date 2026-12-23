#ifndef DISTX_COMPILER_H
#define DISTX_COMPILER_H

#include "../hooks.h"

enum compiler_kind { NOT_COMPILER, C_COMPILER, LOCAL_COMPILER };

enum compiler_kind compiler_kind(const char *path);
int wrap_compiler(int count, char *args[]);
bool plan_compilation(char *args[], int count, struct command_plan *plan);

#endif
