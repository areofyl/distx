/* Single-threaded, read-only source filesystem. Keep the platform-specific
 * struct stat and FUSE calling conventions on this side of the interface. */
#ifdef __OpenBSD__
#define FUSE_USE_VERSION 26
#else
#define FUSE_USE_VERSION 31
#endif
#include <fuse.h>

#include <errno.h>
#include <stdint.h>
#include <string.h>
#include <unistd.h>

typedef int (*lookup_fn)(const char *, int64_t *, int64_t *);
typedef int (*list_fn)(const char *, void *, int64_t);
typedef int (*read_fn)(const char *, void *, size_t, int64_t);

static lookup_fn lookup;
static list_fn list;
static read_fn fetch;

void source_init(lookup_fn metadata, list_fn children, read_fn contents) {
	lookup = metadata;
	list = children;
	fetch = contents;
}

static int attributes(const char *path, struct stat *st) {
	int64_t size = 0, ns = 0;
	int mode = lookup(path, &size, &ns);
	if (mode < 0)
		return mode;
	memset(st, 0, sizeof(*st));
	st->st_mode = mode;
	st->st_nlink = S_ISDIR(mode) ? 2 : 1;
	st->st_size = size;
	st->st_blocks = size / 512 + (size % 512 != 0);
	st->st_uid = getuid();
	st->st_gid = getgid();
	st->st_mtim.tv_sec = ns / 1000000000;
	st->st_mtim.tv_nsec = ns % 1000000000;
	if (st->st_mtim.tv_nsec < 0) {
		st->st_mtim.tv_nsec += 1000000000;
		st->st_mtim.tv_sec--;
	}
	st->st_atim = st->st_ctim = st->st_mtim;
	return 0;
}

#ifdef __OpenBSD__
#define source_getattr attributes
#else
static int source_getattr(const char *path, struct stat *st, struct fuse_file_info *fi) {
	(void)fi;
	return attributes(path, st);
}
#endif

static int source_access(const char *path, int mask) {
	struct stat st;
	int error = attributes(path, &st);
	if (error)
		return error;
	if (mask & W_OK)
		return -EROFS;
	return (mask & X_OK) && !(st.st_mode & S_IXUSR) ? -EACCES : 0;
}

static int source_open(const char *path, struct fuse_file_info *fi) {
	struct stat st;
	int error = attributes(path, &st);
	if (error)
		return error;
	if (S_ISDIR(st.st_mode))
		return -EISDIR;
	if ((fi->flags & O_ACCMODE) != O_RDONLY || (fi->flags & O_TRUNC))
		return -EROFS;
	return 0;
}

static int source_read(const char *path, char *buf, size_t size, off_t off,
		struct fuse_file_info *fi) {
	(void)fi;
	return off < 0 ? -EINVAL : fetch(path, buf, size, off);
}

struct listing {
	void *buf;
	fuse_fill_dir_t fill;
};

int source_emit(void *opaque, const char *name, int64_t next) {
	struct listing *dir = opaque;
#ifdef __OpenBSD__
	return dir->fill(dir->buf, name, NULL, next);
#else
	return dir->fill(dir->buf, name, NULL, next, 0);
#endif
}

#ifdef __OpenBSD__
#define EXTRA_FLAGS
#define UNUSED_FLAGS
#else
#define EXTRA_FLAGS , enum fuse_readdir_flags flags
#define UNUSED_FLAGS (void)flags
#endif

static int source_readdir(const char *path, void *buf, fuse_fill_dir_t fill,
		off_t off, struct fuse_file_info *fi EXTRA_FLAGS) {
	(void)fi;
	UNUSED_FLAGS;
	struct listing dir = {buf, fill};
	return off < 0 ? -EINVAL : list(path, &dir, off);
}

static const struct fuse_operations ops = {
	.getattr = source_getattr,
	.access = source_access,
	.open = source_open,
	.read = source_read,
	.readdir = source_readdir,
};

int source_mount(char *directory) {
	char *args[] = {"distx-source", "-f", "-s", "-o", "ro", directory, NULL};
	return fuse_main(6, args, &ops, NULL);
}

/* Exercise the same operation table without requiring a kernel mount. */
int probe_stat(const char *path, int64_t *size, int64_t *mtime) {
	struct stat st;
#ifdef __OpenBSD__
	int error = ops.getattr(path, &st);
#else
	int error = ops.getattr(path, &st, NULL);
#endif
	if (error)
		return error;
	*size = st.st_size;
	*mtime = (int64_t)st.st_mtim.tv_sec * 1000000000 + st.st_mtim.tv_nsec;
	return st.st_mode;
}

int probe_open(const char *path, int flags) {
	struct fuse_file_info fi = {.flags = flags};
	return ops.open(path, &fi);
}

int probe_read(const char *path, char *buf, size_t size, int64_t off) {
	return ops.read(path, buf, size, off, NULL);
}

typedef int (*visitor)(const char *, int64_t);
static int visit(void *buf, const char *name, const struct stat *st, off_t next
#ifndef __OpenBSD__
		, enum fuse_fill_dir_flags flags
#endif
		) {
	UNUSED_FLAGS;
	(void)st;
	return (*(visitor *)buf)(name, next);
}

int probe_list(const char *path, visitor accept, int64_t off) {
#ifdef __OpenBSD__
	return ops.readdir(path, &accept, visit, off, NULL);
#else
	return ops.readdir(path, &accept, visit, off, NULL, 0);
#endif
}
