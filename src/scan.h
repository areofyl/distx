#ifndef DISTX_SCAN_H
#define DISTX_SCAN_H

#include <stdio.h>
#include <stdbool.h>

struct names {
	char **names;
	size_t count;
};

size_t name_position(const struct names *index, const char *name);
/* When links are present, targets maps each input to its regular file's
 * index. Regular files map to themselves, ineligible links to names->count. */
int scan_inventory(struct names *names, size_t **targets);
void free_names(struct names *names);

struct path_rule {
	const char *name;
	size_t length;
	bool exclude, matched;
};

enum output_mode { OUTPUT_EXPLICIT, OUTPUT_REUSE, OUTPUT_REPORT, OUTPUT_AUTO };

enum scan_format { SCAN_MANIFEST, SCAN_PREVIEW_PATHS };

struct selection {
	const char *inputs_from;
	struct path_rule *rules;
	size_t count;
	const char **outputs;
	size_t output_count;
	enum output_mode mode;
	enum scan_format format;
	FILE *inventory_links; /* Recording only. Collect link names alongside the file list. */
	bool tracked_only, limited, verbose, generic;
};

int select_path(struct selection *files, const char *name, bool exclude);

void write_json_string(FILE *stream, const char *text);
int scan_workspace(const char *directory, FILE *manifest, struct selection *files);

#endif
