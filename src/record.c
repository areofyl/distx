#ifdef __linux__
#define _GNU_SOURCE
#include "workspace.h"
#include "trace.h"

#include <errno.h>
#include <limits.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

struct inventory {
	char root[PATH_MAX];
	size_t prefix;
	struct names files;
	size_t *targets;
	bool *seen;
	size_t count;
};

/* Do not open paths supplied by the child. Resolve . and .. lexically, then
 * match only paths from the same filtered scan that feeds workspace sync. */
static void observe(void *context, const char *path) {
	struct inventory *inventory = context;
	char resolved[2 * PATH_MAX];
	size_t length = 0;
	while (*path) {
		path += strspn(path, "/");
		size_t part = strcspn(path, "/");
		if (part == 2 && !memcmp(path, "..", 2)) {
			while (length && resolved[--length] != '/')
				;
		} else if (part && (part != 1 || *path != '.')) {
			resolved[length++] = '/';
			memcpy(resolved + length, path, part);
			length += part;
		}
		path += part;
	}
	resolved[length] = 0;
	if (length <= inventory->prefix || memcmp(resolved, inventory->root, inventory->prefix) ||
			resolved[inventory->prefix] != '/')
		return;

	const char *name = resolved + inventory->prefix + 1;
	size_t i = name_position(&inventory->files, name);
	if (i == inventory->files.count || inventory->seen[i] || strcmp(inventory->files.names[i], name))
		return;
	size_t target = inventory->targets ? inventory->targets[i] : i;
	if (target == inventory->files.count)
		return;
	inventory->seen[i] = true;
	inventory->count++;
	if (!inventory->seen[target]) {
		inventory->seen[target] = true;
		inventory->count++;
	}
}

/* Publish only a complete list, and never replace a concurrent writer. */
static int publish(const struct inventory *inventory, const char *output) {
	char *temp;
	if (asprintf(&temp, "%s.XXXXXX", output) < 0)
		return -1;
	int fd = mkstemp(temp);
	if (fd < 0) {
		free(temp);
		return -1;
	}
	int status = -1;
	FILE *stream = fdopen(fd, "w");
	if (!stream) {
		close(fd);
		goto done;
	}
	for (size_t i = 0; i < inventory->files.count; i++) {
		if (!inventory->seen[i])
			continue;
		const char *name = inventory->files.names[i];
		if (strchr(name, '\n')) {
			fclose(stream);
			errno = EINVAL;
			goto done;
		}
		if (fprintf(stream, "%s\n", name) < 0) {
			fclose(stream);
			goto done;
		}
	}
	if (!fclose(stream))
		status = link(temp, output);
done:
	unlink(temp);
	free(temp);
	return status;
}

int record_inputs(char *args[]) {
	struct stat st;
	if (!lstat(args[0], &st) || errno != ENOENT) {
		fprintf(stderr, "distx: input list exists or cannot be accessed: %s\n", args[0]);
		return 1;
	}
	struct inventory inventory = {0};
	if (!getcwd(inventory.root, sizeof(inventory.root))) {
		perror("recording root");
		return 1;
	}
	inventory.prefix = strlen(inventory.root);
	int status = 1;
	if (scan_inventory(&inventory.files, &inventory.targets))
		goto done;
	inventory.seen = calloc(inventory.files.count + 1, sizeof(bool));
	if (!inventory.seen) {
		perror("input inventory");
		goto done;
	}
	status = trace_inputs(args + 1, observe, &inventory);
	if (status < 0) {
		perror("distx: cannot trace build inputs");
		status = 1;
	} else if (!status) {
		if (!inventory.count) {
			fprintf(stderr, "distx: cannot record an empty input list\n");
			status = 1;
		} else if (publish(&inventory, args[0])) {
			perror("distx: writing input list");
			status = 1;
		} else {
			fprintf(stderr, "[distx] Recorded %zu of %zu files in %s\n",
				inventory.count, inventory.files.count, args[0]);
		}
	}
done:
	free(inventory.targets);
	free(inventory.seen);
	free_names(&inventory.files);
	return status;
}
#endif
