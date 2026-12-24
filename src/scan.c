#ifndef __OpenBSD__
#define _XOPEN_SOURCE 700
#endif

#include "scan.h"
#include "hooks.h"

#if DISTX_BLAKE3
#include <blake3.h>
#endif
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <inttypes.h>
#include <limits.h>
#include <stdbool.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <unistd.h>

struct index_paths {
	struct names git, inputs;
	struct selection *files;
	int root;
};

int select_path(struct selection *files, const char *name, bool exclude) {
	while (!strncmp(name, "./", 2))
		name += 2;
	size_t n = strlen(name);
	while (n && name[n-1] == '/')
		n--;
	if (!n || *name == '/' || *name == '-' || strstr(name, "//"))
		return -1;
	for (const char *p = name; p && *p; ) {
		size_t length = strcspn(p, "/");
		if ((length == 1 && p[0] == '.') || (length == 2 && !strncmp(p, "..", 2)))
			return -1;
		p = p[length] ? p + length + 1 : NULL;
	}
	struct path_rule *rules = realloc(files->rules, (files->count + 1) * sizeof(*rules));
	if (!rules)
		return -1;
	files->rules = rules;
	rules[files->count++] = (struct path_rule){name, n, exclude, false};
	files->limited |= !exclude;
	return 0;
}

/* Literal paths also match descendants. Never descend into an excluded
 * tree, even if an include names something beneath it. */
static bool selected(struct selection *files, const char *name, bool directory, bool mark) {
	bool include = !files->limited;
	size_t n = strlen(name);
	for (size_t i = 0; i < files->count; i++) {
		struct path_rule *rule = &files->rules[i];
		size_t len = rule->length;
		if (n >= len && !memcmp(name, rule->name, len) && (n == len || name[len] == '/')) {
			if (rule->exclude)
				return false;
			if (mark)
				rule->matched = true;
			include = true;
		} else if (directory && !rule->exclude && len > n &&
				!memcmp(name, rule->name, n) && rule->name[n] == '/') {
			include = true;
		}
	}
	return include;
}

static int compare_names(const void *a, const void *b) {
	return strcmp(*(const char *const *)a, *(const char *const *)b);
}

size_t name_position(const struct names *index, const char *name) {
	size_t low = 0, high = index->count;
	while (low < high) {
		size_t mid = low + (high - low) / 2;
		if (strcmp(index->names[mid], name) < 0)
			low = mid + 1;
		else
			high = mid;
	}
	return low;
}

/* Look up an exact file or the first tracked child of a directory. */
static bool contains(const struct names *index, const char *name, bool directory) {
	char prefix[PATH_MAX + 1];
	if (directory) {
		snprintf(prefix, sizeof(prefix), "%s/", name);
		name = prefix;
	}
	size_t low = name_position(index, name);
	return low < index->count && (directory ? !strncmp(index->names[low], name, strlen(name)) :
		!strcmp(index->names[low], name));
}

/* JSON framing is local to the helper. Preserve arbitrary filename bytes
 * for its filesystem decoder, escaping only JSON syntax and controls. */
void write_json_string(FILE *stream, const char *name) {
	fputc('"', stream);
	for (const unsigned char *p = (const unsigned char *)name; *p; p++) {
		if (*p < 32)
			fprintf(stream, "\\u%04x", (unsigned)*p);
		else {
			if (*p == '"' || *p == '\\')
				fputc('\\', stream);
			fputc(*p, stream);
		}
	}
	fputc('"', stream);
}

static void skipped(const struct selection *files, const char *name, const char *reason) {
	if (!files->verbose)
		return;
	fprintf(stderr, "[distx] Skipped ");
	write_json_string(stderr, name);
	fprintf(stderr, " (%s)\n", reason);
}

/* Git filtering separates enumeration from hashing. Reopen each component
 * under the scanned root without following a directory replaced by a link. */
static int open_input(int root, char *name, char *link_target) {
	int parent = root;
	for (;;) {
		char *slash = strchr(name, '/');
		if (slash)
			*slash = '\0';
		int fd = openat(parent, name, O_RDONLY | O_NOFOLLOW | O_CLOEXEC |
			(slash ? O_DIRECTORY : O_NONBLOCK));
		int error = errno;
		if (fd < 0 && !slash) {
			ssize_t n = readlinkat(parent, name, link_target, PATH_MAX + 1);
			if (n > 0 && n <= PATH_MAX)
				link_target[n] = '\0';
			else
				link_target[0] = '\0';
		}
		if (parent != root)
			close(parent);
		if (slash)
			*slash = '/';
		if (!slash || fd < 0) {
			errno = error;
			return fd;
		}
		parent = fd;
		name = slash + 1;
	}
}

static int hash_file(int fd, const char *path, char *relative, FILE *manifest, bool *first,
		const struct index_paths *index) {
	bool input = index->inputs.count || index->files->limited || contains(&index->git, relative, false);
	struct stat st;
	if (fstat(fd, &st) || !S_ISREG(st.st_mode)) {
		fprintf(stderr, "distx: file changed during scan: %s\n", path);
		close(fd);
		return 1;
	}
	bool executable = st.st_mode & (S_IXUSR | S_IXGRP | S_IXOTH);
	if (!index->files->generic && !input && executable && tools.compiled) {
		int compiled = tools.compiled(fd);
		if (compiled) {
			if (compiled < 0)
				perror(path);
			else
				skipped(index->files, relative, "untracked executable, use --include to select it");
			close(fd);
			return compiled < 0;
		}
	}

	if (!*first)
		fputc(',', manifest);
	*first = false;
	write_json_string(manifest, relative);
	/* The name preview needs only the selection bit to filter installed
	 * products. Avoid hashing or passing file identities to the helper. */
	if (index->files->format == SCAN_PREVIEW_PATHS) {
		close(fd);
		return fprintf(manifest, ":%d", input) < 0;
	}
	char hash[65] = "";
#if DISTX_BLAKE3
	FILE *file = fdopen(fd, "rb");
	if (!file) {
		perror(path);
		close(fd);
		return 1;
	}

	unsigned char buffer[64 * 1024];
	blake3_hasher hasher;
	blake3_hasher_init(&hasher);
	size_t n = fread(buffer, 1, sizeof(buffer), file);
	while (n && !ferror(file)) {
		blake3_hasher_update(&hasher, buffer, n);
		n = fread(buffer, 1, sizeof(buffer), file);
	}
	struct stat after;
	if (fstat(fd, &after) || after.st_ctim.tv_sec != st.st_ctim.tv_sec ||
			after.st_ctim.tv_nsec != st.st_ctim.tv_nsec || after.st_size != st.st_size) {
		fprintf(stderr, "distx: changed during scan: %s\n", path);
		fclose(file);
		return 1;
	}
	if (ferror(file)) {
		perror(path);
		fclose(file);
		return 1;
	}
	fclose(file);

	unsigned char digest[BLAKE3_OUT_LEN];
	blake3_hasher_finalize(&hasher, digest, sizeof(digest));
	static const char hex[] = "0123456789abcdef";
	for (size_t i = 0; i < sizeof(digest); i++) {
		hash[2 * i] = hex[digest[i] >> 4];
		hash[2 * i + 1] = hex[digest[i] & 15];
	}
	hash[sizeof(hash) - 1] = '\0';
#else
	/* The helper rechecks this identity before and after hashing. */
	close(fd);
#endif

	/* The local identity pins the scanned version until upload, even across a queue. */
	if (fprintf(manifest, ":[\"%s\",%d,%jd,[%ju,%ju,%ju,%jd,%ld,%jd,%ld,%d]]",
		hash, executable, (intmax_t)st.st_size, (uintmax_t)st.st_dev,
		(uintmax_t)st.st_ino, (uintmax_t)st.st_mode, (intmax_t)st.st_mtim.tv_sec,
		st.st_mtim.tv_nsec, (intmax_t)st.st_ctim.tv_sec, st.st_ctim.tv_nsec, input) < 0 ||
			ferror(manifest)) {
		perror("workspace manifest");
		return 1;
	}
	return 0;
}

static int scan_directory(char path[PATH_MAX], size_t prefix, FILE *paths,
		const struct index_paths *index, bool generated) {
	struct dirent **entries;
	int count = scandir(path, &entries, NULL, alphasort);
	if (count < 0) {
		perror(path);
		return 1;
	}

	/* Each recursive call appends to the same buffer after its directory. */
	size_t offset = strlen(path);
	if (offset && path[offset - 1] != '/')
		path[offset++] = '/';
	if (!prefix)
		prefix = offset;

	int status = 0;
	for (int i = 0; i < count; i++) {
		const char *name = entries[i]->d_name;
		if (!strcmp(name, ".") || !strcmp(name, "..") || !strcmp(name, ".git") ||
			!strcmp(name, ".distx-test") || !strcmp(name, ".distx") ||
			!strncmp(name, ".distx-slots-", sizeof(".distx-slots-") - 1) ||
			!strncmp(name, ".distx-rotation-", sizeof(".distx-rotation-") - 1) ||
			!strcmp(name, ".ssh") || !strcmp(name, ".gnupg") ||
			!strcmp(name, ".aws") || !strcmp(name, ".netrc") || !strcmp(name, ".env") ||
			!strncmp(name, ".env.", 5))
			continue;

		size_t length = strlen(name);
		if (offset + length >= PATH_MAX) {
			errno = ENAMETOOLONG;
			perror(name);
			status = 1;
			break;
		}
		memcpy(path + offset, name, length + 1);

		struct stat st;
		if (lstat(path, &st) < 0) {
			perror(path);
			status = 1;
			break;
		}
		bool directory = S_ISDIR(st.st_mode);
		struct selection *files = index->files;
		if (index->inputs.count && !contains(&index->inputs, path + prefix, directory))
			continue;
		if (!selected(files, path + prefix, directory, false)) {
			skipped(files, path + prefix, "path filter");
			continue;
		}
		/* Link eligibility also depends on the final set of regular inputs. */
		if (!directory && !S_ISREG(st.st_mode) && !S_ISLNK(st.st_mode)) {
			skipped(files, path + prefix, "special file");
			continue;
		}
		bool skip = generated || (!files->generic && tools.generated && tools.generated(name, directory));
		if ((files->tracked_only || (skip && !files->limited && !index->inputs.count)) &&
				!contains(&index->git, path + prefix, directory)) {
			skipped(files, path + prefix, files->tracked_only ? "untracked" :
				"assumed generated, use --include to select it");
			continue;
		}
		if (directory) {
			status = scan_directory(path, prefix, paths, index, skip);
		} else {
			FILE *links = files->inventory_links;
			if (fprintf(paths, "%s%c", path + prefix, 0) < 0 ||
					(links && S_ISLNK(st.st_mode) && fprintf(links, "%s%c", path + prefix, 0) < 0)) {
				perror("workspace paths");
				status = 1;
			}
		}
		if (status)
			break;
	}

	for (int i = 0; i < count; i++)
		free(entries[i]);
	free(entries);
	return status;
}

/* Check parent worktrees too, including a linked worktree's .git file. */
static int in_worktree(const char *directory) {
	char root[PATH_MAX + sizeof("/.git/HEAD")];
	if (!realpath(directory, root))
		return -1;
	size_t n = strlen(root);
	for (;;) {
		struct stat st;
		memcpy(root + n, "/.git", sizeof("/.git"));
		if (stat(root, &st) == 0) {
			if (S_ISREG(st.st_mode))
				return 1;
			memcpy(root + n, "/.git/HEAD", sizeof("/.git/HEAD"));
			if (stat(root, &st) == 0)
				return S_ISREG(st.st_mode);
			if (errno != ENOENT)
				return -1;
		} else if (errno != ENOENT) {
			return -1;
		}
		if (n <= 1)
			return 0;
		root[n] = '\0';
		n = strrchr(root, '/') - root;
	}
}

/* Spool both sides so a large ignored tree cannot deadlock two pipes. */
static int git_paths(const char *directory, FILE *paths, FILE *result, bool list) {
	if (fseek(paths, 0, SEEK_SET))
		return -1;
	pid_t pid = fork();
	if (pid < 0)
		return -1;
	if (!pid) {
		if (dup2(fileno(paths), STDIN_FILENO) < 0 || dup2(fileno(result), STDOUT_FILENO) < 0)
			_exit(127);
		if (list)
			execlp("git", "git", "-C", directory, "ls-files", "-z", "--cached", "--", ".", (char *)NULL);
		else
			execlp("git", "git", "-C", directory, "check-ignore", "-z", "--stdin", (char *)NULL);
		perror("git");
		_exit(127);
	}
	int status;
	while (waitpid(pid, &status, 0) < 0) {
		if (errno != EINTR)
			return -1;
	}
	/* Git returns one when no paths matched. Other failures must stop the sync. */
	if (!WIFEXITED(status) || WEXITSTATUS(status) > (list ? 0 : 1))
		return -1;
	return fseek(result, 0, SEEK_SET);
}

void free_names(struct names *index) {
	for (size_t i = 0; i < index->count; i++)
		free(index->names[i]);
	free(index->names);
}

static int load_index(FILE *stream, struct names *index, int delimiter) {
	size_t allocated = 0;
	for (;;) {
		char *name = NULL;
		size_t capacity = 0;
		ssize_t n = getdelim(&name, &capacity, delimiter, stream);
		if (n < 1) {
			free(name);
			if (!feof(stream) || ferror(stream))
				return -1;
			break;
		}
		if (name[n - 1] == delimiter)
			name[--n] = 0;
		else if (!delimiter) {
			free(name);
			return -1;
		}
		if (!n || memchr(name, 0, n)) {
			free(name);
			return -1;
		}
		if (index->count == allocated) {
			allocated = allocated ? allocated * 2 : 128;
			char **names = realloc(index->names, allocated * sizeof(*names));
			if (!names) {
				free(name);
				return -1;
			}
			index->names = names;
		}
		index->names[index->count++] = name;
	}
	if (index->count)
		qsort(index->names, index->count, sizeof(*index->names), compare_names);
	return 0;
}

/* Lists select only files found by the normal traversal. Never open a path
 * supplied by a trace directly, or treat a replacement directory as a tree. */
static int load_inputs(const char *path, struct names *inputs) {
	FILE *stream = fopen(path, "r");
	if (!stream) {
		perror(path);
		return -1;
	}
	int status = load_index(stream, inputs, '\n');
	fclose(stream);
	if (status || !inputs->count) {
		fprintf(stderr, "distx: invalid or empty input list: %s\n", path);
		return -1;
	}
	size_t unique = 0;
	for (size_t i = 0; i < inputs->count; i++) {
		char *name = inputs->names[i];
		if (unique && !strcmp(inputs->names[unique - 1], name))
			free(name);
		else
			inputs->names[unique++] = name;
	}
	inputs->count = unique;
	return 0;
}

/* check-ignore emits the matching subset in input order. Keep names
 * NUL-delimited until we have excluded ignored files, before opening them. */
static int write_inputs(const char *directory, FILE *paths, FILE *ignored, FILE *manifest,
		const struct index_paths *index) {
	if (fseek(paths, 0, SEEK_SET)) {
		perror("workspace paths");
		return 1;
	}
	char path[PATH_MAX];
	size_t prefix = strlen(directory);
	memcpy(path, directory, prefix);
	if (path[prefix - 1] != '/')
		path[prefix++] = '/';

	char *name = NULL, *skip = NULL;
	size_t capacity = 0, skip_capacity = 0;
	ssize_t next = getdelim(&skip, &skip_capacity, 0, ignored);
	ssize_t length;
	size_t matched = 0;
	int status = 1;
	bool first = true;
	bool names_only = index->files->inventory_links != NULL;
	if (!names_only)
		fputc('{', manifest);
	while ((length = getdelim(&name, &capacity, 0, paths)) >= 0) {
		if (name[length - 1] || (size_t)length > sizeof(path) - prefix) {
			fprintf(stderr, "distx: invalid workspace path\n");
			goto done;
		}
		if (next == length && !memcmp(skip, name, length)) {
			skipped(index->files, name, "Git ignored");
			next = getdelim(&skip, &skip_capacity, 0, ignored);
			continue;
		}
		memcpy(path + prefix, name, length);
		/* Recording needs the eligible paths before the build, without reading
		 * every file in a potentially very large source tree. */
		if (names_only) {
			if (fwrite(name, 1, length, manifest) != (size_t)length) {
				perror("input inventory");
				goto done;
			}
		} else {
			char target[PATH_MAX + 1];
			target[0] = '\0';
			int fd = open_input(index->root, name, target);
			if (fd < 0 && *target) {
				if (!first)
					fputc(',', manifest);
				first = false;
				write_json_string(manifest, name);
				fputs(":{\"link\":", manifest);
				write_json_string(manifest, target);
				bool required = index->inputs.count != 0;
				for (size_t i = 0; i < index->files->count; i++) {
					struct path_rule *rule = &index->files->rules[i];
					if (!rule->exclude && rule->length == (size_t)length - 1 &&
							!memcmp(rule->name, name, rule->length))
						required = true;
				}
				fprintf(manifest, ",\"required\":%d,\"selected\":%d}", required,
					index->inputs.count || index->files->limited || contains(&index->git, name, false));
			} else if (fd < 0) {
				perror(path);
				goto done;
			} else if (hash_file(fd, path, name, manifest, &first, index)) {
				goto done;
			}
		}
		selected(index->files, name, false, true);
		matched++;
	}
	if (index->inputs.count && matched != index->inputs.count) {
		fprintf(stderr, "distx: %zu missing or ineligible files in %s\n",
			index->inputs.count - matched, index->files->inputs_from);
		goto done;
	}
	for (size_t i = 0; i < index->files->count; i++) {
		struct path_rule *rule = &index->files->rules[i];
		if (!rule->exclude && !rule->matched) {
			fprintf(stderr, "distx: no eligible input matches --include %s\n", rule->name);
			goto done;
		}
	}
	if (next >= 0 || !feof(ignored) || !feof(paths)) {
		fprintf(stderr, "distx: incomplete workspace path filter\n");
		goto done;
	}
	if (!names_only && fputc('}', manifest) == EOF) {
		perror("workspace manifest");
		goto done;
	}
	status = 0;
done:
	free(name);
	free(skip);
	return status;
}

int scan_workspace(const char *directory, FILE *manifest, struct selection *files) {
	char path[PATH_MAX];
	size_t length = strlen(directory);
	if (!length || length >= sizeof(path)) {
		fprintf(stderr, "distx: invalid workspace directory\n");
		return 1;
	}
	memcpy(path, directory, length + 1);
	struct index_paths index = {.files = files, .root = open(directory, O_RDONLY | O_DIRECTORY | O_CLOEXEC)};
	if (index.root < 0) {
		perror(directory);
		return 1;
	}
	FILE *paths = tmpfile();
	FILE *ignored = tmpfile();
	int status = 1;
	if (!paths || !ignored) {
		perror("workspace paths");
		goto done;
	}
	if (files->inputs_from && load_inputs(files->inputs_from, &index.inputs))
		goto done;
	int git = in_worktree(directory);
	if (files->tracked_only && !git) {
		fprintf(stderr, "distx: --tracked requires a Git worktree\n");
		goto done;
	}
	if (git < 0 || (git && (git_paths(directory, paths, ignored, true) ||
			load_index(ignored, &index.git, 0) || ftruncate(fileno(ignored), 0) || fseek(ignored, 0, SEEK_SET)))) {
		fprintf(stderr, "distx: cannot check ignored files or read the Git index\n");
		goto done;
	}
	if (scan_directory(path, 0, paths, &index, false))
		goto done;
	if (git && git_paths(directory, paths, ignored, false)) {
		fprintf(stderr, "distx: cannot check ignored files\n");
		goto done;
	}
	status = write_inputs(directory, paths, ignored, manifest, &index);
	if (!status && ferror(manifest)) {
		perror("workspace manifest");
		status = 1;
	}
done:
	close(index.root);
	free_names(&index.git);
	free_names(&index.inputs);
	if (ignored)
		fclose(ignored);
	if (paths)
		fclose(paths);
	return status;
}

/* Resolve only against the filtered inventory. A symlink is eligible when
 * every intermediate component is a project directory and the leaf is a
 * regular input. Never follow a link to discover a new input. */
static size_t link_destination(const struct names *files, const struct names *links,
		const char *name, const char *target) {
	if (*target == '/')
		return files->count;
	char path[PATH_MAX];
	const char *slash = strrchr(name, '/');
	size_t n = slash ? (size_t)(slash - name) : 0;
	memcpy(path, name, n);
	while (*target) {
		size_t part = strcspn(target, "/");
		if (part == 2 && !memcmp(target, "..", 2)) {
			if (!n)
				return files->count;
			while (n && path[--n] != '/')
				;
		} else if (part && (part != 1 || *target != '.')) {
			if (n)
				path[n++] = '/';
			if (n + part >= sizeof(path))
				return files->count;
			memcpy(path + n, target, part);
			n += part;
			path[n] = 0;
			if (target[part] && !contains(files, path, true))
				return files->count;
		}
		target += part;
		target += strspn(target, "/");
	}
	path[n] = 0;
	size_t pos = name_position(files, path);
	if (pos == files->count || strcmp(files->names[pos], path) || contains(links, path, false))
		return files->count;
	return pos;
}

int scan_inventory(struct names *names, size_t **targets) {
	*targets = NULL;
	struct names links = {0};
	FILE *paths = tmpfile();
	struct selection files = {.generic = true, .inventory_links = tmpfile()};
	int status = 1;
	if (!paths || !files.inventory_links) {
		perror("input inventory");
		goto done;
	}
	if (scan_workspace(".", paths, &files))
		goto done;
	if (fseek(paths, 0, SEEK_SET) || load_index(paths, names, 0) ||
			fseek(files.inventory_links, 0, SEEK_SET) || load_index(files.inventory_links, &links, 0)) {
		perror("distx: cannot load input inventory");
		goto done;
	}
	/* Only reopen links that survived Git filtering. Snapshot their targets
	 * before the traced command can change the project. */
	if (links.count && names->count) {
		*targets = calloc(names->count, sizeof(**targets));
		if (!*targets) {
			perror("input inventory");
			goto done;
		}
		for (size_t i = 0; i < names->count; i++)
			(*targets)[i] = i;
		for (size_t i = 0; i < links.count; i++) {
			char *name = links.names[i];
			size_t pos = name_position(names, name);
			if (pos == names->count || strcmp(names->names[pos], name))
				continue;
			char target[PATH_MAX + 1] = "";
			int fd = open_input(AT_FDCWD, name, target);
			if (fd >= 0)
				close(fd);
			if (!*target) {
				fprintf(stderr, "distx: cannot read inventory symlink: %s\n", name);
				goto done;
			}
			(*targets)[pos] = link_destination(names, &links, name, target);
		}
	}
	status = 0;
done:
	free_names(&links);
	if (files.inventory_links)
		fclose(files.inventory_links);
	if (paths)
		fclose(paths);
	return status;
}
