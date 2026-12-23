#ifndef DISTX_SCAN_H
#define DISTX_SCAN_H

#include <stdio.h>
#include <stdbool.h>

struct path_rule {
	const char *name;
	size_t length;
	bool exclude, matched;
};

struct selection {
	struct path_rule *rules;
	size_t count;
	bool tracked_only, limited;
};

int select_path(struct selection *files, const char *name, bool exclude);

/* A NULL manifest prints the dry-run preview. */
int scan_workspace(const char *directory, FILE *manifest, struct selection *files);

#endif
