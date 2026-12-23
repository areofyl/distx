#ifndef __OpenBSD__
#define _POSIX_C_SOURCE 200809L
#endif

#include "compiler.h"
#include "../process.h"
#include "../session.h"

#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>

static int compile_remote(char *host, char *args[], int count, const struct command_plan *plan);

/* Decide before scheduling so a link never consumes a worker's turn. */
bool plan_compilation(char *args[], int count, struct command_plan *plan) {
	enum compiler_kind kind = compiler_kind(args[0]);
	if (kind != C_COMPILER)
		return kind == NOT_COMPILER;

	bool compile_only = false;
	bool from_stdin = false;
	bool explicit_language = false;
	int src = 0, dst = 0;
	for (int i = 1; i < count; i++) {
		const char *arg = args[i];
		if (!strcmp(arg, "-c")) {
			compile_only = true;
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
		} else if (arg[0] == '@' || !strcmp(arg, "--") || !strcmp(arg, "-E") ||
			!strcmp(arg, "-S") || !strncmp(arg, "-M", 2) || !strncmp(arg, "-Wp,", 4) ||
			!strncmp(arg, "-save-temps", 11) || !strcmp(arg, "-gsplit-dwarf") ||
			!strcmp(arg, "--coverage") || !strcmp(arg, "-ftest-coverage") ||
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
		return compile_only && !src && dst && !strcmp(args[dst], "/dev/null");
	if (explicit_language || !compile_only || !src || !dst || !strcmp(args[dst], "-") || !strcmp(args[dst], "/dev/null"))
		return false;
	plan->execute = compile_remote;
	plan->input = src;
	plan->output = dst;
	return true;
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

static int transfer_object(char *host, char *args[], int input, int output) {
	double start = profiling() ? now_ms() : 0;
	int status = worker_session(host, 0, args, input, output);
	if (profiling()) {
		double elapsed = now_ms() - start;
		if (!status)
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
	status = transfer_object(host, remote, fileno(source), fileno(object));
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

static int publish_object(const char *temp, const char *target, const struct stat *prior) {
	if (!prior) {
		/* A new destination must still be absent at publication time. */
		if (link(temp, target) == 0) {
			if (unlink(temp) < 0)
				perror(temp);
			return 0;
		}
		if (errno != EEXIST) {
			perror(target);
			return 1;
		}
	} else {
		struct stat current;
		if (lstat(target, &current) == 0 && current.st_dev == prior->st_dev &&
				current.st_ino == prior->st_ino && current.st_size == prior->st_size &&
				current.st_ctim.tv_sec == prior->st_ctim.tv_sec &&
				current.st_ctim.tv_nsec == prior->st_ctim.tv_nsec &&
				current.st_mtim.tv_sec == prior->st_mtim.tv_sec &&
				current.st_mtim.tv_nsec == prior->st_mtim.tv_nsec) {
			if (rename(temp, target) == 0)
				return 0;
			perror(target);
			return 1;
		}
	}
	fprintf(stderr, "distx: local output changed during compilation: %s\n", target);
	return 1;
}

static int compile_remote(char *host, char *args[], int count, const struct command_plan *plan) {
	int src = plan->input;
	int dst = plan->output;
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
	struct stat in, out, prior;
	if (fstat(input, &in) < 0) {
		perror(source);
		goto done;
	}
	bool exists = lstat(target, &prior) == 0;
	if (exists) {
		if (!S_ISREG(prior.st_mode) || (in.st_dev == prior.st_dev && in.st_ino == prior.st_ino)) {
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
		"distx", profiling() ? worker_profile : "", name, compress ? "1" : "0"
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
			status = transfer_object(host, remote, source_fd, output);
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
	if (!status)
		status = publish_object(temp, target, exists ? &prior : NULL);
	if (status)
		unlink(temp);
done:
	if (preprocessed)
		fclose(preprocessed);
	close(input);
	return status;
}
