# Generate one C translation unit with distinct, externally visible functions.
BEGIN {
	for (i = 1; i <= functions; i++) {
		print "unsigned mix_" unit "_" i "(unsigned x) {"
		print "	x ^= x >> " (i % 15 + 1) ";"
		print "	x *= " (2 * (unit * functions + i) + 1) "u;"
		print "	return (x ^ (x >> 13)) + " i "u;"
		print "}"
	}

	# Check one result from each object after linking.
	if (unit == 1) {
		for (j = 1; j <= units; j++)
			print "extern unsigned mix_" j "_1(unsigned);"
		print "int main(void) {"
		for (j = 1; j <= units; j++) {
			m = 2 * (j * functions + 1) + 1
			print "	if (mix_" j "_1(1u) != ((" m "u ^ (" m "u >> 13)) + 1u))"
			print "		return 1;"
		}
		print "	return 0;"
		print "}"
	}
}
