#ifndef __OpenBSD__
#define _POSIX_C_SOURCE 200809L
#endif

#include "scheduler.h"
#include "compiler.h"
#include "process.h"
#include "workspace.h"

#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <time.h>
#include <unistd.h>

struct job {
	char **args;
	bool verbose;
	bool sync;
	unsigned flags;
	char *output;
	int count;
	double started;
	struct compilation compile;
	struct selection *files;
};

static int execute_job(char *host, const struct job *job) {
	if (!strcmp(host, "localhost") && !(job->flags & (WORKSPACE_DISCOVER | WORKSPACE_AUTO_OUTPUTS)))
		return run_stage("Local execution", job->args, STDIN_FILENO, STDOUT_FILENO);
	if (job->compile.src)
		return compile_remote(host, job->args, job->count, &job->compile);
	double start = profiling() ? now_ms() : 0;
	int status = job->sync ? run_workspace(host, job->args, job->flags, job->output, job->files) :
		run_ssh(host, job->args, STDIN_FILENO, STDOUT_FILENO);
	if (profiling() && strcmp(host, "localhost"))
		report_time("Remote execution total", start);
	return status;
}

static int run_on_host(char *host, const struct job *job) {
	if (job->verbose)
		fprintf(stderr, "[distx] Executing on %s\n", host);
	if (profiling()) {
		fprintf(stderr, "[distx] Host: %s\n", host);
		report_time("Scheduling", job->started);
	}
	int status = execute_job(host, job);
	if (profiling())
		report_time("Total", job->started);
	return status;
}

static int open_state(const char *kind, const char *key_text) {
	const char *dir = getenv("XDG_RUNTIME_DIR");
	if (!dir || !*dir)
		dir = getenv("HOME");
	if (!dir || !*dir) {
		fprintf(stderr, "Set XDG_RUNTIME_DIR or HOME for host scheduling\n");
		return -1;
	}

	unsigned long key = 5381;
	for (const unsigned char *p = (const unsigned char *)key_text; *p; p++)
		key = key * 33 + *p;

	char path[PATH_MAX];
	int length = snprintf(path, sizeof(path), "%s/.distx-%s-%lx", dir, kind, key);
	if (length < 0 || length >= PATH_MAX) {
		fprintf(stderr, "Host scheduling path too long\n");
		return -1;
	}

	int fd = open(path, O_RDWR | O_CREAT | O_NOFOLLOW | O_CLOEXEC, 0600);
	if (fd < 0)
		perror(path);
	return fd;
}

/* Keep weighted rotation as the preference when multiple hosts are free. */
static int next_slot(const char *hosts, int count) {
	if (count == 1)
		return 0;

	int fd = open_state("rotation", hosts);
	if (fd < 0)
		return -1;
	unsigned int slot = 0;
	if (flock(fd, LOCK_EX) < 0 || read(fd, &slot, sizeof(slot)) < 0) {
		perror("host rotation");
		close(fd);
		return -1;
	}
	slot %= count;
	unsigned int next = (slot + 1) % count;
	if (pwrite(fd, &next, sizeof(next), 0) != sizeof(next)) {
		perror("host rotation");
		close(fd);
		return -1;
	}
	close(fd);
	return slot;
}

static int gcd(int a, int b) {
	while (b) {
		int remainder = a % b;
		a = b;
		b = remainder;
	}
	return a;
}

enum { HOST_BUSY = -2 };

/* Each byte represents one slot. Closing the file releases the reservation. */
static int reserve_slot(const char *host, int slots) {
	int fd = open_state("slots", host);
	if (fd < 0)
		return -1;

	struct flock lock = {.l_type = F_WRLCK, .l_whence = SEEK_SET, .l_len = 1};
	for (lock.l_start = 0; lock.l_start < slots; lock.l_start++) {
		if (fcntl(fd, F_SETLK, &lock) == 0)
			return fd;
		if (errno != EAGAIN && errno != EACCES) {
			perror("reserve slot");
			close(fd);
			return -1;
		}
	}
	close(fd);
	return HOST_BUSY;
}

static int run_from_hosts(const char *hosts, const struct job *job) {
	const char *whitespace = " \t\n\r\v\f";
	if (!hosts)
		return run_on_host("localhost", job);

	struct worker {
		char *host;
		int weight;
	};

	size_t count = 0;
	const char *p = hosts + strspn(hosts, whitespace);
	while (*p) {
		count++;
		p += strcspn(p, whitespace);
		p += strspn(p, whitespace);
	}

	if (!count)
		return run_on_host("localhost", job);

	int status = 1;
	char *list = strdup(hosts);
	struct worker *workers = calloc(count, sizeof(*workers));
	if (!list || !workers) {
		perror("DISTX_HOSTS");
		goto cleanup;
	}

	int total = 0;
	int divisor = 0;
	char *host = strtok(list, whitespace);
	for (size_t i = 0; i < count; i++) {
		char *suffix = strchr(host, '/');
		long weight = 1;
		if (suffix) {
			*suffix++ = '\0';
			char *end;
			errno = 0;
			weight = strtol(suffix, &end, 10);
			if (errno || *suffix == '+' || *end || weight < 1) {
				fprintf(stderr, "Invalid DISTX_HOSTS slot count: %s\n", suffix);
				goto cleanup;
			}
		}
		if (weight > INT_MAX - total) {
			fprintf(stderr, "Total DISTX_HOSTS slots exceed %d\n", INT_MAX);
			goto cleanup;
		}
		if (!*host || *host == '-') {
			fprintf(stderr, "Invalid host in DISTX_HOSTS\n");
			goto cleanup;
		}
		workers[i] = (struct worker){host, weight};
		total += weight;
		divisor = gcd(divisor, weight);
		host = strtok(NULL, whitespace);
	}

	/* Reduce 4:8 to 1:2 so smaller batches also share the work. */
	int slot = next_slot(hosts, total / divisor);
	if (slot < 0)
		goto cleanup;

	size_t start = 0;
	while (slot >= workers[start].weight / divisor) {
		slot -= workers[start].weight / divisor;
		start++;
	}

	for (;;) {
		for (size_t i = 0; i < count; i++) {
			struct worker *worker = &workers[(start + i) % count];
			int fd = reserve_slot(worker->host, worker->weight);
			if (fd == HOST_BUSY)
				continue;
			if (fd < 0)
				goto cleanup;
			status = run_on_host(worker->host, job);
			close(fd);
			goto cleanup;
		}
		/* All hosts are busy. Retry without holding any reservations. */
		nanosleep(&(struct timespec){.tv_nsec = 10000000}, NULL);
	}

cleanup:
	free(workers);
	free(list);
	return status;
}

static bool build_command(char *args[]) {
	const char *tool = strrchr(args[0], '/');
	tool = tool ? tool + 1 : args[0];
	if (!strcmp(tool, "make") || !strcmp(tool, "gmake") || !strcmp(tool, "ninja"))
		return true;
	if (!args[1])
		return false;
	bool build = !strcmp(args[1], "build") || !strcmp(args[1], "test");
	if (!strcmp(tool, "cargo"))
		return build || !strcmp(args[1], "check") || !strcmp(args[1], "run");
	return !strcmp(tool, "go") && build;
}

int run_job(char *host, char *args[], int count, bool verbose, enum sync_mode sync, char *output, bool reuse, struct selection *files) {
	struct job job = {.args = args, .verbose = verbose, .files = files, .count = count};
	if (profiling())
		job.started = now_ms();
	job.output = output;
	job.flags = (verbose ? WORKSPACE_VERBOSE : 0) | (profiling() ? WORKSPACE_PROFILE : 0) |
		(reuse ? WORKSPACE_REUSE : 0) | (sync == SYNC_DISCOVER ? WORKSPACE_DISCOVER : 0) |
		(sync == SYNC_BUILD ? WORKSPACE_AUTO_OUTPUTS : 0);
	job.sync = output || sync == SYNC_ON || sync == SYNC_DISCOVER || sync == SYNC_BUILD ||
		(sync == SYNC_AUTO && build_command(args));
	if (!host)
		host = getenv("DISTX_HOST");
	/* Only the pool may choose a local link or compiler probe. A pinned
	 * command still runs on its requested host even without a C adapter. */
	if (!job.sync && sync != SYNC_OFF && !can_distribute(args, count, &job.compile) && !(host && *host))
		return run_on_host("localhost", &job);
	if (host && *host) {
		if (*host == '-') {
			fprintf(stderr, "Invalid DISTX_HOST: host cannot start with '-'\n");
			return 1;
		}
		return run_on_host(host, &job);
	}

	return run_from_hosts(getenv("DISTX_HOSTS"), &job);
}
