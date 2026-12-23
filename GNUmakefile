# Extra developer benchmarks use GNU Make job and pattern rules.
include Makefile

ifneq ($(filter benchmark,$(MAKECMDGOALS)),)
FILES ?= 12
BENCH_FUNCTIONS := 2000
BENCH_UNITS := $(shell awk -v n='$(subst ','"'"',$(FILES))' \
	'BEGIN { if (n ~ /^[1-9][0-9]*$$/) for (i=1; i<=n; i++) print i }')
ifeq ($(strip $(BENCH_UNITS)),)
$(error FILES must be a positive integer)
endif
BENCH_OBJECTS = $(BENCH_UNITS:%=.distx-test/bench-%.o)

.PHONY: benchmark $(BENCH_OBJECTS)
benchmark: $(BENCH_OBJECTS)
	@$(TEST_CC) $(LDFLAGS) -o .distx-test/benchmark $^ $(LDLIBS)
	@./.distx-test/benchmark
	@echo "Benchmark passed ($(FILES) files, $$(($(FILES) * $(BENCH_FUNCTIONS))) functions)."

$(BENCH_OBJECTS): .distx-test/bench-%.o: benchmarks/benchmark.awk distx | .distx-test
	@awk -v unit=$* -v units=$(FILES) -v functions=$(BENCH_FUNCTIONS) -f $< > $(@:.o=.c)
	@$(TEST_CC) $(CPPFLAGS) $(CFLAGS) -O2 -c $(@:.o=.c) -o $@

endif

# Example: DISTX_HOSTS="localhost/11 foo/1" make -j12 compare FILES=120 RUNS=3
.PHONY: compare
compare: export JOBS ?= $(or $(patsubst -j%,%,$(filter -j%,$(MAKEFLAGS))),12)
compare: distx
	@python3 -u benchmarks/compare.py "$(MAKE)"

# Replay two saved outputs offline, e.g. make benchmark-delta BEFORE=old AFTER=new RUNS=5
.PHONY: benchmark-delta benchmark-delta-sizes benchmark-delta-patches
benchmark-delta:
	@python3 -B benchmarks/benchmark_delta.py

benchmark-delta-sizes:
	@python3 -B benchmarks/benchmark_delta.py --compare-sizes

benchmark-delta-patches:
	@python3 -B benchmarks/benchmark_delta.py --compare-patches
