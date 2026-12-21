CFLAGS ?= -Wall -Wextra

distx: main.o
	$(CC) $(CFLAGS) $(LDFLAGS) -o $@ $< $(LDLIBS)

main.o: main.c
	$(CC) $(CPPFLAGS) $(CFLAGS) -c $< -o $@

TEST_CC = ./distx run --verbose cc
TEST_OBJECTS = $(addprefix .distx-test/,$(addsuffix .o,main 1 2 3 4 5 6 7 8 9 10 11))

.PHONY: test $(TEST_OBJECTS) clean
test: $(TEST_OBJECTS)
	$(TEST_CC) $(LDFLAGS) -o .distx-test/check $^ $(LDLIBS)
	./.distx-test/check

# Recompile the sample every time, keeping just one entry point for the linker.
$(TEST_OBJECTS): .distx-test/%.o: test.c distx | .distx-test
	$(TEST_CC) $(CPPFLAGS) $(CFLAGS) $(if $(filter-out main,$*),-Dmain=sample_$*) -c $< -o $@

.distx-test:
	mkdir -p $@

BENCH_UNITS = 1 2 3 4 5 6 7 8 9 10 11 12
BENCH_OBJECTS = $(BENCH_UNITS:%=.distx-test/bench-%.o)

.PHONY: benchmark $(BENCH_OBJECTS)
benchmark: $(BENCH_OBJECTS)
	@$(TEST_CC) $(LDFLAGS) -o .distx-test/benchmark $^ $(LDLIBS)
	@./.distx-test/benchmark
	@echo "Benchmark passed (12 files, 24,000 functions)."

$(BENCH_OBJECTS): .distx-test/bench-%.o: benchmark.awk distx | .distx-test
	@awk -v unit=$* -v units=$(words $(BENCH_UNITS)) -v functions=2000 -f $< > $(@:.o=.c)
	@$(TEST_CC) $(CPPFLAGS) $(CFLAGS) -O2 -c $(@:.o=.c) -o $@

clean:
	$(RM) distx main.o
	$(RM) $(TEST_OBJECTS) .distx-test/check
	$(RM) $(BENCH_OBJECTS) $(BENCH_OBJECTS:.o=.c) .distx-test/benchmark
