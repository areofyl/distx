#ifndef __OpenBSD__
#define _POSIX_C_SOURCE 200809L
#endif
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <poll.h>
#include <signal.h>
#include <stdbool.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/file.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

static bool profile;
static double started;

static double now_ms(void) {
	struct timespec ts;
	clock_gettime(CLOCK_MONOTONIC, &ts);
	return ts.tv_sec * 1000.0 + ts.tv_nsec / 1000000.0;
}

static void report_time(const char *stage, double start) {
	fprintf(stderr, "[distx] %s: %.2f ms\n", stage, now_ms() - start);
}

static int run_command(char *args[], int input, int output) {
	pid_t pid = fork();

	if (pid < 0) {
		perror("fork");
		return 1;
	}

	if (pid == 0) {
		if ((input != STDIN_FILENO && dup2(input, STDIN_FILENO) < 0) ||
			(output != STDOUT_FILENO && dup2(output, STDOUT_FILENO) < 0)) {
			perror("dup2");
			_exit(1);
		}
		execvp(args[0], args);
		perror("execvp");
		_exit(1);
	}

	int status;
	if (waitpid(pid, &status, 0) < 0) {
		perror("waitpid");
		return 1;
	}
	return WIFEXITED(status) ? WEXITSTATUS(status) : 1;
}

static int run_stage(const char *stage, char *args[], int input, int output) {
	if (!profile)
		return run_command(args, input, output);

	double start = now_ms();
	int status = run_command(args, input, output);
	report_time(stage, start);
	return status;
}

/* The worker appends a fixed-size elapsed time after the object in profile mode.
 * Strip it before decompression or installing the object. */
static int finish_profile(int fd, double elapsed) {
	char trailer[25] = {0};
	off_t end = lseek(fd, 0, SEEK_END);
	if (end < 24 || pread(fd, trailer, 24, end - 24) != 24 ||
		strncmp(trailer, "DXT:", 4) || ftruncate(fd, end - 24) < 0) {
		fprintf(stderr, "[distx] Missing remote timing data\n");
		return 1;
	}
	double worker = strtod(trailer + 4, NULL) / 1000.0;
	if (worker > 0)
		fprintf(stderr, "[distx] Transport and profiler overhead (estimated): %.2f ms\n", elapsed - worker);
	return 0;
}

static int run_ssh(char *host, char *args[], int input, int output) {
	/* SSH sends one command string to the remote shell. Quote each argument. */
	size_t size = 0;
	for (int i = 0; args[i]; i++) {
		size += 4 * strlen(args[i]) + 3;
	}

	char *command = malloc(size);
	if (!command) {
		perror("malloc");
		return 1;
	}

	char *out = command;
	for (int i = 0; args[i]; i++) {
		if (i > 0)
			*out++ = ' ';
		*out++ = '\'';
		for (const char *p = args[i]; *p; p++) {
			if (*p == '\'') {
				memcpy(out, "'\\''", 4);
				out += 4;
			} else {
				*out++ = *p;
			}
		}
		*out++ = '\'';
	}
	*out = '\0';

	char *ssh_args[] = {"ssh", "--", host, command, NULL};
	char *binary_args[] = {"ssh", "-T", "--", host, command, NULL};
	int status = run_command(output == STDOUT_FILENO ? ssh_args : binary_args, input, output);
	free(command);
	return status;
}

static int worker_session(char *host, int count, char **args, int input, int output);

static int run_remote(char *host, char *args[], int input, int output) {
	double start = profile ? now_ms() : 0;
	int status;
	if (output == STDOUT_FILENO)
		status = run_ssh(host, args, input, output);
	else
		status = worker_session(host, 0, args, input, output);
	if (profile) {
		double elapsed = now_ms() - start;
		if (!status && output != STDOUT_FILENO)
			status = finish_profile(output, elapsed);
		fprintf(stderr, "[distx] Remote execution total: %.2f ms\n", elapsed);
	}
	return status;
}

static int preprocess(char *args[], int count, int dst, int output) {
	char **local = calloc(count + 1, sizeof(*local));
	if (!local) {
		perror("calloc");
		return 1;
	}
	for (int i = 0; i < count; i++)
		local[i] = strcmp(args[i], "-c") == 0 ? "-E" : args[i];
	local[dst] = "-";
	int status = run_stage("Preprocessing", local, STDIN_FILENO, output);
	free(local);
	if (!status && lseek(output, 0, SEEK_SET) < 0) {
		perror("lseek");
		return 1;
	}
	return status;
}

static int run_compressed(char *host, char *remote[], int input, int output) {
	FILE *source = tmpfile();
	FILE *object = tmpfile();
	int status = 1;
	if (!source || !object) {
		perror("tmpfile");
		goto done;
	}

	char *encode[] = {"zstd", "-q", "-1", "-c", NULL};
	char *decode[] = {"zstd", "-q", "-d", "-c", NULL};
	if (run_stage("Compression", encode, input, fileno(source)) != 0)
		goto done;
	if (fseek(source, 0, SEEK_SET) != 0) {
		perror("rewind source");
		goto done;
	}
	status = run_remote(host, remote, fileno(source), fileno(object));
	if (status)
		goto done;
	if (fseek(object, 0, SEEK_SET) != 0) {
		perror("rewind object");
		status = 1;
		goto done;
	}
	status = run_stage("Decompression", decode, fileno(object), output);
done:
	if (source)
		fclose(source);
	if (object)
		fclose(object);
	return status;
}

/* Use one worker-side monotonic clock. Diagnostics stay on stderr. */
static char worker_profile[] =
	"use Time::HiRes qw(clock_gettime CLOCK_MONOTONIC);\n"
	"sub now { clock_gettime(CLOCK_MONOTONIC) }\n"
	"my $start = my $last = now();\n"
	"sub stage {\n"
	"\tmy $end = now();\n"
	"\tprintf STDERR \"[distx] %s: %.2f ms\\n\", $_[0], 1000 * ($end - $last);\n"
	"\t$last = $end;\n"
	"}\n"
	"my ($name, $zip) = splice @ARGV, 0, 2;\n"
	"my $dir = qx(mktemp -d /tmp/distx.XXXXXXXXXX);\n"
	"chomp $dir;\n"
	"die \"mktemp failed\" unless $dir && !$?;\n"
	"sub cleanup {\n"
	"\tchdir '/' or die $!;\n"
	"\tsystem('rm', '-rf', $dir) == 0 or die \"cleanup failed\";\n"
	"\t$dir = undef;\n"
	"\tstage('Worker cleanup');\n"
	"}\n"
	"END { my $status = $?; cleanup() if $dir; $? = $status }\n"
	"chdir $dir or die $!;\n"
	"stage('Worker setup');\n"
	"system('sh', '-c', $zip ? 'zstd -qdc > \"$1\"' : 'cat > \"$1\"', 'distx', $name) == 0 or die \"source transfer failed\";\n"
	"stage('Source receive and unpack');\n"
	"my $rc = system('sh', '-c', 'exec \"$@\" >&2', 'distx', @ARGV);\n"
	"stage('Remote compilation');\n"
	"exit 1 if $rc == -1 || ($rc & 127);\n"
	"exit($rc >> 8) if $rc;\n"
	"system($zip ? ('zstd', '-q', '-1', '-c', 'result.o') : ('cat', 'result.o')) == 0 or die \"object transfer failed\";\n"
	"stage('Object pack and send');\n"
	"cleanup();\n"
	"printf 'DXT:%020d', (now() - $start) * 1000000;\n";

static int compile_remote(char *host, char *args[], int count, int src, int dst) {
	const char *source = args[src];
	const char *target = args[dst];
	char *name = strrchr(args[src], '/');
	name = name ? name + 1 : args[src];
	if (*name == '-' || *name == '@') {
		fprintf(stderr, "Unsupported source filename: %s\n", name);
		return 1;
	}

	int input = open(source, O_RDONLY | O_CLOEXEC);
	if (input < 0) {
		perror(source);
		return 1;
	}

	/* Keep the previous object intact until SSH and the compiler both succeed. */
	int status = 1;
	FILE *preprocessed = NULL;
	char *compiler = getenv("DISTX_REMOTE_CC");
	struct stat in, out;
	if (fstat(input, &in) < 0) {
		perror(source);
		goto done;
	}
	if (lstat(target, &out) == 0) {
		if (!S_ISREG(out.st_mode) || (in.st_dev == out.st_dev && in.st_ino == out.st_ino)) {
			fprintf(stderr, "Refusing to overwrite %s\n", target);
			goto done;
		}
	} else if (errno != ENOENT) {
		perror(target);
		goto done;
	}
	if (compiler && *compiler) {
		preprocessed = tmpfile();
		if (!preprocessed) {
			perror("tmpfile");
			goto done;
		}
		int result = preprocess(args, count, dst, fileno(preprocessed));
		if (result) {
			status = result;
			goto done;
		}
		/* The .i suffix tells the remote compiler the source is preprocessed. */
		name = "source.i";
	}

	char temp[PATH_MAX];
	int length = snprintf(temp, sizeof(temp), "%s.distx-XXXXXX", target);
	if (length < 0 || length >= PATH_MAX) {
		fprintf(stderr, "Output path too long\n");
		goto done;
	}
	int output = mkstemp(temp);
	if (output < 0) {
		perror(temp);
		goto done;
	}

	/* Send the source on stdin and reserve stdout for the binary object. */
	char *setting = getenv("DISTX_COMPRESS");
	bool compress = setting && !strcmp(setting, "1");
	char *wrapper[] = {
		"sh", "-c",
		"set -e; timing=$1; shift; "
		"if [ -n \"$timing\" ]; then "
		"if command -v perl >/dev/null; then exec perl -e \"$timing\" -- \"$@\"; fi; "
		"echo '[distx] Perl unavailable, reporting only remote total' >&2; fi; "
		"dir=$(mktemp -d /tmp/distx.XXXXXXXXXX); "
		"trap 'rm -rf \"$dir\"' EXIT; cd \"$dir\"; "
		"compressed=$2; "
		"if [ \"$compressed\" = 1 ]; then zstd -qdc; else cat; fi > \"./$1\"; "
		"shift 2; \"$@\" >&2; "
		"if [ \"$compressed\" = 1 ]; then zstd -q -1 -c result.o; else cat result.o; fi; "
		"if [ -n \"$timing\" ]; then printf 'DXT:%020d' 0; fi",
		"distx", profile ? worker_profile : "", name, compress ? "1" : "0"
	};
	size_t prefix = sizeof(wrapper) / sizeof(wrapper[0]);
	char **remote = calloc(prefix + count + 1, sizeof(*remote));
	if (remote) {
		memcpy(remote, wrapper, sizeof(wrapper));
		memcpy(remote + prefix, args, count * sizeof(*args));
		if (preprocessed)
			remote[prefix] = compiler;
		remote[prefix + src] = name;
		remote[prefix + dst] = "result.o";
		int source_fd = preprocessed ? fileno(preprocessed) : input;
		if (compress)
			status = run_compressed(host, remote, source_fd, output);
		else
			status = run_remote(host, remote, source_fd, output);
		free(remote);
	} else {
		perror("calloc");
	}
	if (!status && (fstat(output, &out) < 0 || !out.st_size)) {
		fprintf(stderr, "No object received from %s\n", host);
		status = 1;
	}
	if (close(output) < 0) {
		perror(temp);
		status = 1;
	}
	if (!status && rename(temp, target) < 0) {
		perror(target);
		status = 1;
	}
	if (status)
		unlink(temp);
done:
	if (preprocessed)
		fclose(preprocessed);
	close(input);
	return status;
}

struct job {
	char **args;
	bool verbose;
	int count, src, dst;
};

/* Decide before scheduling so a link never consumes a worker's turn. */
static bool can_distribute(struct job *job) {
	char **args = job->args;
	const char *compiler = strrchr(args[0], '/');
	compiler = compiler ? compiler + 1 : args[0];
	if (strcmp(compiler, "cc") && strcmp(compiler, "gcc") && strcmp(compiler, "clang"))
		return true;

	bool compile = false;
	bool from_stdin = false;
	bool explicit_language = false;
	int src = 0, dst = 0;
	for (int i = 1; i < job->count; i++) {
		const char *arg = args[i];
		if (!strcmp(arg, "-c")) {
			compile = true;
		} else if (!strcmp(arg, "-o")) {
			if (dst || !args[i + 1])
				return false;
			dst = ++i;
		} else if (!strcmp(arg, "-")) {
			from_stdin = true;
		} else if (!strcmp(arg, "-x")) {
			explicit_language = true;
			if (!args[++i] || strcmp(args[i], "c"))
				return false;
		} else if (!strcmp(arg, "-I") || !strcmp(arg, "-D") || !strcmp(arg, "-U")) {
			if (!args[++i])
				return false;
		} else if (!strcmp(arg, "-E") || !strcmp(arg, "-S") || !strncmp(arg, "-M", 2) ||
			!strcmp(arg, "-fsyntax-only") || !strncmp(arg, "-o", 2)) {
			return false;
		} else if (arg[0] != '-') {
			const char *ext = strrchr(arg, '.');
			if (src || !ext || strcmp(ext, ".c"))
				return false;
			src = i;
		}
	}
	if (from_stdin)
		return compile && !src && dst && !strcmp(args[dst], "/dev/null");
	if (explicit_language || !compile || !src || !dst || !strcmp(args[dst], "-") || !strcmp(args[dst], "/dev/null"))
		return false;
	job->src = src;
	job->dst = dst;
	return true;
}

static int execute_job(char *host, const struct job *job) {
	if (strcmp(host, "localhost") == 0)
		return run_stage("Local execution", job->args, STDIN_FILENO, STDOUT_FILENO);
	if (job->src)
		return compile_remote(host, job->args, job->count, job->src, job->dst);
	return run_remote(host, job->args, STDIN_FILENO, STDOUT_FILENO);
}

static int run_on_host(char *host, const struct job *job) {
	if (job->verbose)
		fprintf(stderr, "[distx] Executing on %s\n", host);
	if (profile) {
		fprintf(stderr, "[distx] Host: %s\n", host);
		report_time("Scheduling", started);
	}
	int status = execute_job(host, job);
	if (profile)
		report_time("Total", started);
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

/* Keep command stdin separate from the worker's control channel. */
static int worker_exec(char **args, bool framed, bool separate_errors, int input) {
	int output[2];
	if (pipe(output) < 0) {
		perror("pipe");
		return 1;
	}
	int errors[2] = {-1, -1};
	if (separate_errors && pipe(errors) < 0) {
		perror("pipe");
		close(output[0]);
		close(output[1]);
		return 1;
	}
	pid_t pid = fork();
	if (pid == 0) {
		close(output[0]);
		if (input < 0)
			input = open("/dev/null", O_RDONLY);
		if (input < 0 || dup2(input, STDIN_FILENO) < 0 || dup2(output[1], STDOUT_FILENO) < 0) {
			perror("worker redirection");
			_exit(1);
		}
		close(input);
		close(output[1]);
		if (separate_errors) {
			close(errors[0]);
			if (dup2(errors[1], STDERR_FILENO) < 0)
				_exit(1);
			close(errors[1]);
		}
		execvp(args[0], args);
		perror(args[0]);
		_exit(127);
	}
	close(output[1]);
	if (separate_errors)
		close(errors[1]);
	if (pid < 0) {
		perror("fork");
		close(output[0]);
		if (separate_errors)
			close(errors[0]);
		return 1;
	}

	/* The original SSH client's stderr is no longer attached in a session. */
	struct pollfd streams[] = {{output[0], POLLIN, 0}, {errors[0], POLLIN, 0}};
	int active = separate_errors ? 2 : 1;
	while (active) {
		if (poll(streams, 2, -1) < 0) {
			if (errno == EINTR)
				continue;
			return 1;
		}
		for (int i = 0; i < 2; i++) {
			if (!streams[i].revents)
				continue;
			char buffer[8192];
			ssize_t n = read(streams[i].fd, buffer, sizeof(buffer));
			if (n <= 0) {
				close(streams[i].fd);
				streams[i].fd = -1;
				active--;
				continue;
			}
			if (framed)
				printf("%s %zd\n", i ? "DIAG" : "DATA", n);
			if (fwrite(buffer, 1, n, stdout) != (size_t)n || fflush(stdout) == EOF)
				return 1;
		}
	}
	int status;
	if (waitpid(pid, &status, 0) < 0)
		return 1;
	return WIFEXITED(status) ? WEXITSTATUS(status) : 128 + WTERMSIG(status);
}

#define MAX_REQUEST (1024 * 1024)
#define INPUT_CHUNK 16384

/* EXECI adds binary chunks with 16-bit network-order lengths, ending in zero.
 * Spool before executing so an early exit cannot desynchronize the session. */
static bool receive_input(FILE **input) {
	char buffer[INPUT_CHUNK];
	for (;;) {
		uint16_t size;
		if (fread(&size, sizeof(size), 1, stdin) != 1)
			return false;
		size_t n = ntohs(size);
		if (!n)
			return !*input || fseek(*input, 0, SEEK_SET) == 0;
		if (n > sizeof(buffer) || fread(buffer, 1, n, stdin) != n)
			return false;
		if (!*input)
			*input = tmpfile();
		if (!*input || fwrite(buffer, 1, n, *input) != n) {
			perror("worker stdin");
			return false;
		}
	}
}

/* EXECV carries NUL-terminated arguments. No shell expansion or quoting. */
static bool worker_execv(const char *size, bool session, bool with_input) {
	char *end;
	unsigned long length = strtoul(size, &end, 10);
	if (*end || !length || length > MAX_REQUEST)
		return false;
	char *data = malloc(length);
	if (!data)
		return false;
	FILE *input = NULL;
	bool ok = false;
	if (puts("READY") == EOF || fflush(stdout) == EOF ||
		fread(data, 1, length, stdin) != length || data[length - 1] != '\0')
		goto done;
	if (with_input && !receive_input(&input))
		goto done;

	size_t count = 0;
	for (size_t i = 0; i < length; i++)
		count += data[i] == '\0';
	char **args = calloc(count + 1, sizeof(*args));
	if (!args)
		goto done;
	char *next = data;
	for (size_t i = 0; i < count; i++) {
		args[i] = next;
		next += strlen(next) + 1;
	}
	printf("EXIT %d\n", worker_exec(args, true, session, input ? fileno(input) : -1));
	free(args);
	ok = true;
done:
	if (input)
		fclose(input);
	free(data);
	return ok;
}

static int run_worker(void) {
	bool session = false;
	char line[4096];
	while (fgets(line, sizeof(line), stdin)) {
		char *newline = strchr(line, '\n');
		if (!newline) {
			int c;
			while ((c = getchar()) != EOF && c != '\n')
				;
			line[0] = '\0';
		} else {
			if (newline > line && newline[-1] == '\r')
				newline--;
			*newline = '\0';
		}

		if (!strcmp(line, "QUIT")) {
			puts("BYE");
			return fflush(stdout) == EOF;
		} else if (!strcmp(line, "SESSION")) {
			session = true;
			puts("READY");
		} else if (!strcmp(line, "PING")) {
			puts("PONG");
		} else if (!strncmp(line, "EXECV ", 6) || !strncmp(line, "EXECI ", 6)) {
			if (!worker_execv(line + 6, session, line[4] == 'I'))
				return 1;
		} else if (!strncmp(line, "EXEC ", 5)) {
			char *args[2049];
			size_t count = 0;
			for (char *word = strtok(line + 5, " \t"); word; word = strtok(NULL, " \t"))
				args[count++] = word;
			args[count] = NULL;
			if (count)
				printf("EXIT %d\n", worker_exec(args, false, false, -1));
			else
				puts("ERR missing command");
		} else {
			puts("ERR unknown request");
		}
		if (fflush(stdout) == EOF)
			return 1;
	}
	return ferror(stdin) ? 1 : 0;
}

static bool exchange(int request, int response, const char *command, const char *expected) {
	size_t length = strlen(command);
	if (write(request, command, length) != (ssize_t)length) {
		perror("worker request");
		return false;
	}
	for (const char *p = expected; *p; p++) {
		char c;
		if (read(response, &c, 1) != 1 || c != *p) {
			fprintf(stderr, "[distx] Missing or invalid worker response, expected %s", expected);
			return false;
		}
	}
	return true;
}

static bool write_all(int fd, const void *data, size_t length) {
	const char *p = data;
	while (length) {
		ssize_t n = write(fd, p, length);
		if (n < 0 && errno == EINTR)
			continue;
		if (n <= 0)
			return false;
		p += n;
		length -= n;
	}
	return true;
}

static bool send_input(int fd, int input) {
	char buffer[INPUT_CHUNK];
	for (;;) {
		ssize_t n = read(input, buffer, sizeof(buffer));
		if (n < 0 && errno == EINTR)
			continue;
		if (n < 0) {
			perror("stdin");
			return false;
		}
		uint16_t size = htons((uint16_t)n);
		if (!write_all(fd, &size, sizeof(size)) || !write_all(fd, buffer, n))
			return false;
		if (!n)
			return true;
	}
}

static bool execute_request(int channel, char **args, int input, int output, int *result) {
	size_t length = 0;
	for (int i = 0; args[i]; i++)
		length += strlen(args[i]) + 1;
	if (length > MAX_REQUEST) {
		fprintf(stderr, "Command arguments too large\n");
		return false;
	}
	char header[64];
	bool with_input = !isatty(input);
	snprintf(header, sizeof(header), "%s %zu\n", with_input ? "EXECI" : "EXECV", length);
	if (!exchange(channel, channel, header, "READY\n"))
		return false;
	for (int i = 0; args[i]; i++) {
		if (!write_all(channel, args[i], strlen(args[i]) + 1))
			return false;
	}
	if (with_input && !send_input(channel, input))
		return false;

	for (;;) {
		size_t i = 0;
		do {
			if (i == sizeof(header) - 1 || read(channel, &header[i], 1) != 1)
				return false;
		} while (header[i++] != '\n');
		header[i - 1] = '\0';
		bool diagnostic = !strncmp(header, "DIAG ", 5);
		int stream = diagnostic ? STDERR_FILENO : output;
		if (!diagnostic && strncmp(header, "DATA ", 5) && strncmp(header, "EXIT ", 5))
			return false;
		char *end;
		unsigned long value = strtoul(header + 5, &end, 10);
		if (*end || end == header + 5)
			return false;
		if (header[0] == 'E') {
			if (value > 255)
				return false;
			*result = value;
			return true;
		}
		char buffer[8192];
		if (!value || value > sizeof(buffer))
			return false;
		while (value) {
			ssize_t n = read(channel, buffer, value);
			if (n <= 0 || !write_all(stream, buffer, n))
				return false;
			value -= n;
		}
	}
}

static pid_t start_worker(char *host, int *channel, int listener, int ready) {
	int pair[2];
	if (socketpair(AF_UNIX, SOCK_STREAM, 0, pair) < 0) {
		perror("socketpair");
		return -1;
	}
	pid_t pid = fork();
	if (pid == 0) {
		close(pair[0]);
		if (listener >= 0) {
			close(listener);
			close(ready);
		}
		if (dup2(pair[1], STDIN_FILENO) < 0 || dup2(pair[1], STDOUT_FILENO) < 0)
			_exit(1);
		close(pair[1]);
		if (!strcmp(host, "localhost"))
			_exit(run_worker());
		execlp("ssh", "ssh", "-T", "--", host,
			"if command -v distx >/dev/null; then exec distx worker; "
			"else exec \"$HOME/.local/bin/distx\" worker; fi", (char *)NULL);
		perror("ssh");
		_exit(1);
	}
	close(pair[1]);
	if (pid < 0) {
		perror("fork");
		close(pair[0]);
		return -1;
	}
	*channel = pair[0];
	return pid;
}

static bool session_address(char *host, struct sockaddr_un *addr, bool create) {
	const char *home = getenv("HOME");
	if (!home || !*home || strchr(host, '/')) {
		errno = EINVAL;
		return false;
	}
	char dir[PATH_MAX];
	if (snprintf(dir, sizeof(dir), "%s/.distx-sessions", home) >= PATH_MAX) {
		errno = ENAMETOOLONG;
		return false;
	}
	if (create && mkdir(dir, 0700) < 0 && errno != EEXIST)
		return false;
	struct stat st;
	if (lstat(dir, &st) < 0)
		return false;
	if (!S_ISDIR(st.st_mode) || st.st_uid != geteuid() || (st.st_mode & 077)) {
		errno = EACCES;
		return false;
	}
	addr->sun_family = AF_UNIX;
	int n = snprintf(addr->sun_path, sizeof(addr->sun_path), "%s/%s.sock", dir, host);
	if (n < 0 || (size_t)n >= sizeof(addr->sun_path)) {
		errno = ENAMETOOLONG;
		return false;
	}
	return true;
}

static int open_session(const struct sockaddr_un *addr) {
	int fd = socket(AF_UNIX, SOCK_STREAM, 0);
	if (fd < 0)
		return -1;
	if (connect(fd, (const struct sockaddr *)addr, sizeof(*addr)) < 0) {
		int error = errno;
		close(fd);
		errno = error;
		return -1;
	}
	return fd;
}

/* Lend the worker socket to exactly one client until it acknowledges completion. */
static int pass_channel(int client, int channel) {
	char tag = 'W';
	struct iovec data = {&tag, 1};
	union {
		struct cmsghdr align;
		char bytes[CMSG_SPACE(sizeof(int))];
	} control = {0};
	struct msghdr msg = {0};
	msg.msg_iov = &data;
	msg.msg_iovlen = 1;
	msg.msg_control = control.bytes;
	msg.msg_controllen = sizeof(control.bytes);
	struct cmsghdr *header = CMSG_FIRSTHDR(&msg);
	if (channel >= 0) {
		header->cmsg_level = SOL_SOCKET;
		header->cmsg_type = SCM_RIGHTS;
		header->cmsg_len = CMSG_LEN(sizeof(int));
		memcpy(CMSG_DATA(header), &channel, sizeof(channel));
		return sendmsg(client, &msg, 0) == 1 ? channel : -1;
	}
	if (recvmsg(client, &msg, 0) != 1 || tag != 'W')
		return -1;
	header = CMSG_FIRSTHDR(&msg);
	if (!header || header->cmsg_level != SOL_SOCKET || header->cmsg_type != SCM_RIGHTS ||
		header->cmsg_len != CMSG_LEN(sizeof(int)))
		return -1;
	memcpy(&channel, CMSG_DATA(header), sizeof(channel));
	return channel;
}

static void serve_session(char *host, int listener, const char *path, int ready) {
	int channel;
	pid_t worker = start_worker(host, &channel, listener, ready);
	if (worker < 0)
		_exit(1);
	signal(SIGPIPE, SIG_IGN);
	bool running = exchange(channel, channel, "SESSION\n", "READY\n");
	if (running)
		running = write(ready, "Y", 1) == 1;
	close(ready);

	int disconnect = -1;
	while (running) {
		struct pollfd fds[] = {{listener, POLLIN, 0}, {channel, POLLIN, 0}};
		if (poll(fds, 2, -1) < 0 || fds[1].revents)
			break;
		int client = accept(listener, NULL, NULL);
		if (client < 0)
			break;
		char op;
		if (read(client, &op, 1) == 1) {
			if (op == 'D') {
				disconnect = client;
				break;
			}
			if (op == 'B' && pass_channel(client, channel) >= 0) {
				/* An interrupted client may leave a partial reply. Retire that session. */
				running = read(client, &op, 1) == 1 && op == 'K';
			}
		}
		close(client);
	}

	unlink(path);
	close(listener);
	bool clean = disconnect >= 0 && exchange(channel, channel, "QUIT\n", "BYE\n");
	close(channel);
	waitpid(worker, NULL, 0);
	if (clean)
		write(disconnect, "Y", 1);
	_exit(clean ? 0 : 1);
}

static int manage_session(char *host, bool start) {
	struct sockaddr_un addr = {0};
	if (!session_address(host, &addr, start)) {
		perror("session path");
		return 1;
	}
	int fd = open_session(&addr);
	if (fd >= 0) {
		if (start) {
			close(fd);
			printf("[distx] Already connected to %s\n", host);
			return 0;
		}
		signal(SIGPIPE, SIG_IGN);
		bool ok = exchange(fd, fd, "D", "Y");
		close(fd);
		if (ok)
			printf("[distx] Disconnected from %s\n", host);
		return ok ? 0 : 1;
	}
	if (!start) {
		fprintf(stderr, "[distx] No session for %s\n", host);
		return 1;
	}
	if (errno == ECONNREFUSED) {
		struct stat st;
		if (lstat(addr.sun_path, &st) == 0 && S_ISSOCK(st.st_mode))
			unlink(addr.sun_path);
	}
	int listener = socket(AF_UNIX, SOCK_STREAM, 0);
	if (listener < 0 || bind(listener, (struct sockaddr *)&addr, sizeof(addr)) < 0) {
		perror("session socket");
		return 1;
	}
	int ready[2];
	if (listen(listener, 32) < 0 || pipe(ready) < 0) {
		perror("session setup");
		unlink(addr.sun_path);
		return 1;
	}
	pid_t pid = fork();
	if (pid == 0) {
		close(ready[0]);
		if (setsid() < 0)
			_exit(1);
		int nullfd = open("/dev/null", O_RDWR);
		for (int i = 0; i <= 2; i++) {
			if (dup2(nullfd, i) < 0)
				_exit(1);
		}
		close(nullfd);
		serve_session(host, listener, addr.sun_path, ready[1]);
	}
	close(listener);
	close(ready[1]);
	char reply;
	if (pid < 0 || read(ready[0], &reply, 1) != 1) {
		unlink(addr.sun_path);
		fprintf(stderr, "[distx] Could not start session. Check SSH and update the worker on %s.\n", host);
		return 1;
	}
	close(ready[0]);
	printf("[distx] Connected to %s\n", host);
	return 0;
}

static int worker_session(char *host, int count, char **args, int input, int output) {
	struct sockaddr_un addr = {0};
	int client = session_address(host, &addr, false) ? open_session(&addr) : -1;
	/* Only fall back before sending a request. Never retry an in-flight job. */
	if (output != STDOUT_FILENO) {
		if (profile)
			fprintf(stderr, "[distx] Transport: %s\n", client >= 0 ? "persistent worker" : "SSH");
		if (client < 0)
			return run_ssh(host, args, input, output);
	}

	int channel;
	pid_t pid = -1;
	if (client >= 0) {
		signal(SIGPIPE, SIG_IGN);
		if (write(client, "B", 1) != 1 || (channel = pass_channel(client, -1)) < 0) {
			fprintf(stderr, "[distx] Session unavailable for %s\n", host);
			return 1;
		}
	} else {
		pid = start_worker(host, &channel, -1, -1);
		if (pid < 0)
			return 1;
		signal(SIGPIPE, SIG_IGN);
	}

	int result = 0;
	bool ok = true;
	if (args) {
		ok = execute_request(channel, args, input, output, &result);
		if (!ok)
			fprintf(stderr, "[distx] Worker execution failed. Check the worker version.\n");
	}
	for (int i = 0; i < count; i++) {
		double start = now_ms();
		ok = exchange(channel, channel, "PING\n", "PONG\n");
		if (!ok)
			break;
		double elapsed = now_ms() - start;
		if (!i)
			printf("[distx] Connected to %s\n", host);
		printf("[distx] PONG %.2f ms%s\n", elapsed, !i && client < 0 ? " (includes startup)" : "");
		fflush(stdout);
	}
	if (client >= 0) {
		close(channel);
		if (ok)
			write(client, "K", 1);
		close(client);
		return ok ? result : 1;
	}
	if (ok)
		ok = exchange(channel, channel, "QUIT\n", "BYE\n");
	close(channel);
	int status;
	if (waitpid(pid, &status, 0) < 0) {
		perror("waitpid");
		return 1;
	}
	if (WIFEXITED(status) && WEXITSTATUS(status))
		return WEXITSTATUS(status);
	return ok && WIFEXITED(status) ? result : 1;
}

static int usage(const char *program) {
	fprintf(stderr, "Usage: %s run [--verbose] [--profile] [--host <host>] <command> [args...]\n", program);
	fprintf(stderr, "       %s connect|disconnect <host>\n", program);
	fprintf(stderr, "       %s exec <host> <command> [args...]\n", program);
	fprintf(stderr, "       %s ping <host> [-c count]\n", program);
	fprintf(stderr, "       %s worker\n", program);
	return 1;
}

int main(int argc, char *argv[]) {
	if (argc == 2 && strcmp(argv[1], "--help") == 0) {
		puts("Usage: distx run [--verbose] [--profile] [--host <host>] <command> [args...]\n"
			"       distx connect|disconnect <host>\n"
			"       distx exec <host> <command> [args...]\n"
			"       distx ping <host> [-c count]\n"
			"       distx worker\n"
			"\nCommands:\n"
			"  run        Execute a command\n"
			"  connect    Reuse one worker for C compilations, exec and ping\n"
			"  disconnect Close the session after the current command\n"
			"  exec       Run a worker command with piped or redirected stdin\n"
			"  ping       Measure worker round trips in one session (default 1)\n"
			"  worker     Serve PING, EXEC, EXECV, EXECI and QUIT on stdin\n"
			"\nOptions:\n"
			"  --host <host>  Run via SSH or use localhost to run locally\n"
			"  --verbose      Print the selected host to stderr\n"
			"  --profile      Print timings to stderr (worker detail uses Perl Time::HiRes)\n"
			"  --help         Show help\n"
			"  --version      Show version\n"
			"\nRemote C compilation:\n"
			"  cc -c file.c -o file.o  Send one source and save the object locally\n"
			"  make -j12 CC=\"distx run cc\"  Distribute C compilations and link locally\n"
			"\nEnvironment:\n"
			"  DISTX_REMOTE_CC  Preprocess locally and use this remote C compiler\n"
			"  DISTX_COMPRESS   Set to 1 to compress remote C transfers with zstd\n"
			"  DISTX_HOST     Default host unless --host is given\n"
			"  DISTX_HOSTS    Use available host[/slots] entries (default 1 per host)\n"
			"                 Example: DISTX_HOSTS=\"localhost/4 foo/8\"");
		return 0;
	}

	if (argc == 2 && strcmp(argv[1], "--version") == 0) {
		puts("distx 0.0.1");
		return 0;
	}

	if (argc == 2 && strcmp(argv[1], "worker") == 0)
		return run_worker();

	if (argc == 3 && (!strcmp(argv[1], "connect") || !strcmp(argv[1], "disconnect"))) {
		if (!*argv[2] || argv[2][0] == '-')
			return usage(argv[0]);
		return manage_session(argv[2], !strcmp(argv[1], "connect"));
	}

	if (argc >= 4 && !strcmp(argv[1], "exec")) {
		if (!*argv[2] || argv[2][0] == '-')
			return usage(argv[0]);
		return worker_session(argv[2], 0, &argv[3], STDIN_FILENO, STDOUT_FILENO);
	}

	if (argc >= 3 && !strcmp(argv[1], "ping")) {
		if (!*argv[2] || argv[2][0] == '-')
			return usage(argv[0]);
		if (argc == 3)
			return worker_session(argv[2], 1, NULL, STDIN_FILENO, STDOUT_FILENO);
		if (argc != 5 || strcmp(argv[3], "-c"))
			return usage(argv[0]);
		char *end;
		errno = 0;
		long count = strtol(argv[4], &end, 10);
		if (errno || *end || count < 1 || count > INT_MAX)
			return usage(argv[0]);
		return worker_session(argv[2], count, NULL, STDIN_FILENO, STDOUT_FILENO);
	}

	if (argc < 3 || strcmp(argv[1], "run") != 0)
		return usage(argv[0]);

	bool verbose = false;
	char *host = NULL;
	int i = 2;
	while (i < argc) {
		if (strcmp(argv[i], "--verbose") == 0) {
			verbose = true;
			i++;
		} else if (strcmp(argv[i], "--profile") == 0) {
			profile = true;
			i++;
		} else if (strcmp(argv[i], "--host") == 0) {
			if (host || i + 1 >= argc || !argv[i + 1][0] || argv[i + 1][0] == '-')
				return usage(argv[0]);
			host = argv[i + 1];
			i += 2;
		} else {
			break;
		}
	}
	if (i == argc)
		return usage(argv[0]);

	if (profile)
		started = now_ms();
	struct job job = {.args = &argv[i], .verbose = verbose, .count = argc - i};
	if (!can_distribute(&job))
		return run_on_host("localhost", &job);

	if (!host)
		host = getenv("DISTX_HOST");
	if (host && *host) {
		if (*host == '-') {
			fprintf(stderr, "Invalid DISTX_HOST: host cannot start with '-'\n");
			return 1;
		}
		return run_on_host(host, &job);
	}

	return run_from_hosts(getenv("DISTX_HOSTS"), &job);
}
