CFLAGS ?= -Wall -Wextra
BLAKE3_CFLAGS ?= $(shell pkg-config --cflags libblake3 2>/dev/null)
BLAKE3_LIBS ?= $(shell pkg-config --libs libblake3 2>/dev/null || echo -lblake3)

PREFIX ?= $(HOME)/.local
BINDIR ?= $(PREFIX)/bin
INSTALL ?= install

OBJECTS = build/main.o build/process.o build/compiler.o build/scheduler.o \
	build/protocol.o build/worker.o build/adapters.o build/session.o build/workspace.o build/scan.o

distx: $(OBJECTS)
	$(CC) $(CFLAGS) $(LDFLAGS) -o $@ $^ $(BLAKE3_LIBS) $(LDLIBS)

.PHONY: install uninstall
install: distx
	mkdir -p "$(DESTDIR)$(BINDIR)"
	$(INSTALL) -m 755 distx "$(DESTDIR)$(BINDIR)/distx"

uninstall:
	$(RM) "$(DESTDIR)$(BINDIR)/distx"

build/%.o: src/%.c | build
	$(CC) $(CPPFLAGS) $(CFLAGS) -c $< -o $@

build:
	mkdir -p $@

# Optional on either end of the artifact transfer. Build for that machine.
build/chunks.so: src/chunks.c | build
	$(CC) $(CPPFLAGS) -O3 $(CFLAGS) -fPIC -shared $(LDFLAGS) -o $@ $< -lz $(LDLIBS)

# The Python helper looks for the optional library in the user's home.
CHUNK_DIR = $(HOME)/.local/lib/distx
.PHONY: install-chunks uninstall-chunks test-chunks
install-chunks: build/chunks.so
	mkdir -p "$(DESTDIR)$(CHUNK_DIR)"
	$(INSTALL) -m 755 $< "$(DESTDIR)$(CHUNK_DIR)/chunks.so.tmp"
	mv "$(DESTDIR)$(CHUNK_DIR)/chunks.so.tmp" "$(DESTDIR)$(CHUNK_DIR)/chunks.so"

uninstall-chunks:
	$(RM) "$(DESTDIR)$(CHUNK_DIR)/chunks.so"

test-chunks: build/chunks.so
	@sh tests/chunks.sh

build/main.o: src/process.h src/protocol.h src/scheduler.h src/session.h src/workspace.h
build/workspace.o build/scan.o: CPPFLAGS += $(BLAKE3_CFLAGS)
build/main.o build/session.o build/scheduler.o build/scan.o: src/scan.h
build/workspace.o: src/scan.h src/workspace.h src/process.h src/session.h build/sync.inc

# Embed the helper so a standalone distx binary can run it on both machines.
build/sync.inc: src/embed.py src/sync.py src/artifacts.py src/transfer.py src/receiver.py src/changes.py src/products.py src/storage.py src/adapters.py | build
	python3 $< > $@.tmp
	mv $@.tmp $@
build/process.o: src/process.h
build/compiler.o: src/compiler.h src/process.h src/session.h
build/adapters.o build/scheduler.o: src/adapters.h
build/scheduler.o: src/scheduler.h src/compiler.h src/process.h src/workspace.h
build/protocol.o build/worker.o: src/protocol.h
build/session.o: src/session.h src/process.h src/protocol.h src/workspace.h

TEST_CC = ./distx run --verbose cc
TEST_OBJECTS = $(addprefix .distx-test/,$(addsuffix .o,main 1 2 3 4 5 6 7 8 9 10 11))

.PHONY: test test-sync $(TEST_OBJECTS) clean
test-sync: distx
	sh tests/hosts.sh
	sh tests/sync.sh
	sh tests/storage.sh
	sh tests/workspace.sh
	sh tests/workspace.sh --connected

test: $(TEST_OBJECTS) | test-sync
	$(TEST_CC) $(LDFLAGS) -o .distx-test/check $^ $(LDLIBS)
	./.distx-test/check

# Recompile the sample every time, keeping just one entry point for the linker.
$(TEST_OBJECTS): .distx-test/%.o: tests/test.c distx | .distx-test
	$(TEST_CC) $(CPPFLAGS) $(CFLAGS) $(if $(filter-out main,$*),-Dmain=sample_$*) -c $< -o $@

.distx-test:
	mkdir -p $@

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

# Keep saved benchmark inputs and measurements in .distx-test subdirectories.
clean:
	$(RM) distx $(OBJECTS) build/sync.inc build/sync.inc.tmp build/chunks.so
	$(RM) test test.o test-arm.o test.bc returned.o
	$(RM) $(TEST_OBJECTS) .distx-test/check
	$(RM) .distx-test/bench-*.o .distx-test/bench-*.c .distx-test/benchmark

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
