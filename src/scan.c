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
	char **names;
	size_t count;
	struct selection *files;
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

/* Look up an exact file or the first tracked child of a directory. */
static bool tracked(const struct index_paths *index, const char *name, bool directory) {
	char prefix[PATH_MAX + 1];
	if (directory) {
		snprintf(prefix, sizeof(prefix), "%s/", name);
		name = prefix;
	}
	size_t low = 0, high = index->count;
	while (low < high) {
		size_t mid = low + (high - low) / 2;
		if (strcmp(index->names[mid], name) < 0)
			low = mid + 1;
		else
			high = mid;
	}
	return low < index->count && (directory ? !strncmp(index->names[low], name, strlen(name)) :
		!strcmp(index->names[low], name));
}

/* JSON framing is local to the helper. Preserve arbitrary filename bytes
 * for its filesystem decoder, escaping only JSON syntax and controls. */
static void write_name(FILE *stream, const char *name) {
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
	write_name(stderr, name);
	fprintf(stderr, " (%s)\n", reason);
}

static int hash_file(const char *path, const char *relative, FILE *manifest, bool *first,
		const struct index_paths *index) {
	bool input = index->files->limited || tracked(index, relative, false);
	int fd = open(path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK);
	if (fd < 0) {
		perror(path);
		return 1;
	}
	struct stat st;
	if (fstat(fd, &st) || !S_ISREG(st.st_mode)) {
		fprintf(stderr, "distx: file changed during scan: %s\n", path);
		close(fd);
		return 1;
	}
	FILE *file = fdopen(fd, "rb");
	if (!file) {
		perror(path);
		close(fd);
		return 1;
	}

	unsigned char buffer[64 * 1024];
	bool executable = st.st_mode & (S_IXUSR | S_IXGRP | S_IXOTH);
	size_t initial = executable ? 4 : (DISTX_BLAKE3 ? sizeof(buffer) : 0);
	size_t n = fread(buffer, 1, initial, file);
	/* Keep executable scripts, but skip compiled ELF programs without a suffix. */
	if (!index->files->generic && !input && executable && n == 4 && !memcmp(buffer, "\177ELF", 4)) {
		skipped(index->files, relative, "untracked executable, use --include to select it");
		fclose(file);
		return 0;
	}

	char hash[65] = "";
#if DISTX_BLAKE3
	blake3_hasher hasher;
	blake3_hasher_init(&hasher);
	while (n && !ferror(file)) {
		blake3_hasher_update(&hasher, buffer, n);
		n = fread(buffer, 1, sizeof(buffer), file);
	}
#endif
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

#if DISTX_BLAKE3
	unsigned char digest[BLAKE3_OUT_LEN];
	blake3_hasher_finalize(&hasher, digest, sizeof(digest));
	static const char hex[] = "0123456789abcdef";
	for (size_t i = 0; i < sizeof(digest); i++) {
		hash[2 * i] = hex[digest[i] >> 4];
		hash[2 * i + 1] = hex[digest[i] & 15];
	}
	hash[sizeof(hash) - 1] = '\0';

#endif

	if (!*first)
		fputc(',', manifest);
	*first = false;
	write_name(manifest, relative);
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
		if (!selected(files, path + prefix, directory, false)) {
			skipped(files, path + prefix, "path filter");
			continue;
		}
		if (!directory && !S_ISREG(st.st_mode)) {
			skipped(files, path + prefix, "symlink or special file");
			continue;
		}
		bool skip = generated || (!files->generic && tools.generated && tools.generated(name, directory));
		if ((files->tracked_only || (skip && !files->limited)) &&
				!tracked(index, path + prefix, directory)) {
			skipped(files, path + prefix, files->tracked_only ? "untracked" :
				"assumed generated, use --include to select it");
			continue;
		}
		if (directory) {
			status = scan_directory(path, prefix, paths, index, skip);
		} else {
			if (fprintf(paths, "%s%c", path + prefix, 0) < 0) {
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

static int load_index(FILE *stream, struct index_paths *index) {
	size_t allocated = 0;
	for (;;) {
		char *name = NULL;
		size_t capacity = 0;
		ssize_t n = getdelim(&name, &capacity, 0, stream);
		if (n < 1 || name[n - 1]) {
			free(name);
			if (n >= 0 || !feof(stream))
				return -1;
			break;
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

/* check-ignore emits the matching subset in input order. Keep names
 * NUL-delimited until we have excluded ignored files, before opening them. */
static int hash_inputs(const char *directory, FILE *paths, FILE *ignored, FILE *manifest,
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
	int status = 1;
	bool first = true;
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
		selected(index->files, name, false, true);
		if (hash_file(path, name, manifest, &first, index))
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
	if (fputc('}', manifest) == EOF) {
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
	struct index_paths index = {.files = files};
	FILE *paths = tmpfile();
	FILE *ignored = tmpfile();
	int status = 1;
	if (!paths || !ignored) {
		perror("workspace paths");
		goto done;
	}
	int git = in_worktree(directory);
	if (files->tracked_only && !git) {
		fprintf(stderr, "distx: --tracked requires a Git worktree\n");
		goto done;
	}
	if (git < 0 || (git && (git_paths(directory, paths, ignored, true) ||
			load_index(ignored, &index) || ftruncate(fileno(ignored), 0) || fseek(ignored, 0, SEEK_SET)))) {
		fprintf(stderr, "distx: cannot check ignored files or read the Git index\n");
		goto done;
	}
	if (scan_directory(path, 0, paths, &index, false))
		goto done;
	if (git && git_paths(directory, paths, ignored, false)) {
		fprintf(stderr, "distx: cannot check ignored files\n");
		goto done;
	}
	/* Both local helper transports read [output paths, input records]. */
	fputs("[[", manifest);
	for (size_t i = 0; i < files->output_count; i++) {
		if (i)
			fputc(',', manifest);
		write_name(manifest, files->outputs[i]);
	}
	fputs("],", manifest);
	status = hash_inputs(directory, paths, ignored, manifest, &index);
	if (!status && (fputc(']', manifest) == EOF || ferror(manifest))) {
		perror("workspace manifest");
		status = 1;
	}
done:
	for (size_t i = 0; i < index.count; i++)
		free(index.names[i]);
	free(index.names);
	if (ignored)
		fclose(ignored);
	if (paths)
		fclose(paths);
	return status;
}
