#define _POSIX_C_SOURCE 200809L
#include <fcntl.h>
#include <stdint.h>
#include <string.h>
#include <sys/stat.h>
#include <time.h>

int distx_validate_v1(int fd, const char *names, size_t length,
	const unsigned char *records, size_t bytes);

/* Matches the native-endian =QQqqQ layout in tree.py. */
struct stamp {
	uint64_t ino, size;
	int64_t ctime_ns, mtime_ns;
	uint64_t mode;
};

/* Compare without overflowing on dates outside the int64 nanosecond range. */
static int same_time(struct timespec actual, int64_t ns) {
	int64_t seconds = ns / 1000000000;
	long fraction = ns % 1000000000;
	if (fraction < 0) {
		seconds--;
		fraction += 1000000000;
	}
	return actual.tv_sec == seconds && actual.tv_nsec == fraction;
}

/* Check a batch of basenames relative to an already verified directory.
 * Any mismatch or error sends the batch back to the ordinary Python check. */
int distx_validate_v1(int fd, const char *names, size_t length,
		const unsigned char *records, size_t bytes) {
	while (length) {
		const char *end = memchr(names, '\0', length);
		struct stamp expected;
		if (!end || end == names || memchr(names, '/', end - names) || bytes < sizeof(expected))
			return 0;
		memcpy(&expected, records, sizeof(expected));
		struct stat st;
		if (fstatat(fd, names, &st, AT_SYMLINK_NOFOLLOW) || !S_ISREG(st.st_mode) ||
				st.st_ino != expected.ino || (uint64_t)st.st_size != expected.size ||
				!same_time(st.st_ctim, expected.ctime_ns) ||
				!same_time(st.st_mtim, expected.mtime_ns) || st.st_mode != expected.mode)
			return 0;
		length -= end - names + 1;
		names = end + 1;
		records += sizeof(expected);
		bytes -= sizeof(expected);
	}
	return bytes == 0;
}
