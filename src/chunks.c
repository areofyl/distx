#include <stddef.h>
#include <zlib.h>

size_t distx_chunk_end_v1(const unsigned char *data, size_t size, size_t limit);

/* Keep the cuts identical to python_chunk_end, including the midpoint. */
size_t distx_chunk_end_v1(const unsigned char *data, size_t size, size_t limit) {
	size_t stop = size < limit ? size : limit;
	size_t start = limit / 8;
	if (start < 32)
		return stop;

	for (size_t end = start; end <= stop; end++) {
		if ((data[end - 1] & 15) != 1)
			continue;
		size_t mask = limit / (end < limit / 2 ? 16 : 128) - 1;
		if (!(crc32(0, data + end - 32, 32) & mask))
			return end;
	}
	return stop;
}
