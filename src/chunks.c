#include <stddef.h>
#include <stdint.h>
#include <string.h>
#include <zlib.h>

size_t distx_chunk_end_v1(const unsigned char *data, size_t size, size_t limit);
void distx_patch_v1(const unsigned char *data, const unsigned char *base,
	unsigned char *out, size_t size, int decode);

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

/* Patches subtract the basis from a little-endian integer spanning the
 * entire chunk. Add the complemented basis plus one to subtract, carrying
 * across word boundaries and discarding the final overflow. */
void distx_patch_v1(const unsigned char *data, const unsigned char *base,
		unsigned char *out, size_t size, int decode) {
	uint32_t mask = decode ? 0 : UINT32_MAX;
	unsigned carry = !decode;
	size_t i = 0;
#if defined(__BYTE_ORDER__) && __BYTE_ORDER__ == __ORDER_LITTLE_ENDIAN__
	for (; size - i >= 4; i += 4) {
		uint32_t a, b;
		memcpy(&a, data + i, sizeof(a));
		memcpy(&b, base + i, sizeof(b));
		uint64_t sum = (uint64_t)a + (b ^ mask) + carry;
		uint32_t word = (uint32_t)sum;
		memcpy(out + i, &word, sizeof(word));
		carry = sum >> 32;
	}
#endif
	for (; i < size; i++) {
		unsigned sum = data[i] + (base[i] ^ (mask & 255)) + carry;
		out[i] = (unsigned char)sum;
		carry = sum >> 8;
	}
}
