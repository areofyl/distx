CFLAGS ?= -Wall -Wextra
BLAKE3_CFLAGS ?= `pkg-config --cflags libblake3 2>/dev/null || true`
BLAKE3_LIBS ?= `pkg-config --libs libblake3 2>/dev/null || true`

RM ?= rm -f
PREFIX ?= $(HOME)/.local
BINDIR ?= $(PREFIX)/bin
INSTALL ?= install

OBJECTS = build/main.o build/process.o build/scheduler.o \
	build/protocol.o build/worker.o build/session.o build/workspace.o build/scan.o
ADAPTER_OBJECTS = build/compiler.o build/tools.o

distx: $(OBJECTS) $(ADAPTER_OBJECTS)
	$(CC) $(CFLAGS) $(LDFLAGS) -o $@ $(OBJECTS) $(ADAPTER_OBJECTS) $(BLAKE3_LIBS) $(LDLIBS)

.PHONY: install uninstall
install: distx
	mkdir -p "$(DESTDIR)$(BINDIR)"
	$(INSTALL) -m 755 distx "$(DESTDIR)$(BINDIR)/distx"

uninstall:
	$(RM) "$(DESTDIR)$(BINDIR)/distx"

# Only the native session protocol is needed for ping, exec and remote C jobs.
.PHONY: worker install-worker uninstall-worker test-worker
worker: build/distx-worker

build/distx-worker: src/worker.c src/protocol.h
	@mkdir -p build
	$(CC) $(CPPFLAGS) $(CFLAGS) -DDISTX_STANDALONE_WORKER $(LDFLAGS) -o $@ src/worker.c $(LDLIBS)

install-worker: build/distx-worker
	mkdir -p "$(DESTDIR)$(BINDIR)"
	$(INSTALL) -m 755 build/distx-worker "$(DESTDIR)$(BINDIR)/distx-worker"

uninstall-worker:
	$(RM) "$(DESTDIR)$(BINDIR)/distx-worker"

test-worker: distx build/distx-worker
	sh tests/worker.sh

$(OBJECTS):
	@mkdir -p build
	name=$(@F); $(CC) $(CPPFLAGS) $(BLAKE3_CFLAGS) $(CFLAGS) -c src/$${name%.o}.c -o $@

# Optional on either end of the artifact transfer. Build for that machine.
build/chunks.so: src/chunks.c
	@mkdir -p build
	$(CC) $(CPPFLAGS) -O3 $(CFLAGS) -fPIC -shared $(LDFLAGS) -o $@ src/chunks.c -lz $(LDLIBS)

# The Python helper looks for the optional library in the user's home.
CHUNK_DIR = $(HOME)/.local/lib/distx
.PHONY: install-chunks uninstall-chunks test-chunks
install-chunks: build/chunks.so
	mkdir -p "$(DESTDIR)$(CHUNK_DIR)"
	$(INSTALL) -m 755 build/chunks.so "$(DESTDIR)$(CHUNK_DIR)/chunks.so.tmp"
	mv "$(DESTDIR)$(CHUNK_DIR)/chunks.so.tmp" "$(DESTDIR)$(CHUNK_DIR)/chunks.so"

uninstall-chunks:
	$(RM) "$(DESTDIR)$(CHUNK_DIR)/chunks.so"

test-chunks: build/chunks.so
	@sh tests/chunks.sh

# The workspace helper can hash inputs with hashlib when BLAKE3 is absent.
.PHONY: check-hash
check-hash:
	@:
build/hash.h: check-hash
	@mkdir -p build
	@if test -n "$(BLAKE3_LIBS)"; then echo '#define DISTX_BLAKE3 1'; else echo '#define DISTX_BLAKE3 0'; fi > $@.tmp
	@cmp -s $@.tmp $@ || mv $@.tmp $@
	@$(RM) $@.tmp

build/main.o build/scan.o: build/hash.h
build/scan.o: src/scan.c
build/protocol.o: src/protocol.c
build/worker.o: src/worker.c
build/main.o: src/main.c src/process.h src/protocol.h src/scheduler.h src/session.h src/workspace.h
build/main.o build/session.o build/scheduler.o build/scan.o: src/scan.h
build/workspace.o: src/workspace.c src/scan.h src/workspace.h src/process.h src/session.h build/sync.inc

# Embed the helper so a standalone distx binary can run it on both machines.
build/sync.inc: src/embed.py src/sync.py src/artifacts.py src/transfer.py src/receiver.py src/changes.py src/products.py src/storage.py src/adapters/__init__.py
	@mkdir -p build
	python3 src/embed.py > $@.tmp
	mv $@.tmp $@
build/process.o: src/process.c src/process.h
build/main.o build/scheduler.o build/scan.o: src/hooks.h
build/compiler.o: src/adapters/compiler.c src/process.h src/session.h
build/tools.o: src/adapters/tools.c
$(ADAPTER_OBJECTS): src/hooks.h src/adapters/compiler.h
	@mkdir -p build
	name=$(@F); $(CC) $(CPPFLAGS) $(CFLAGS) -c src/adapters/$${name%.o}.c -o $@

build/scheduler.o: src/scheduler.c src/scheduler.h src/process.h src/workspace.h
build/protocol.o build/worker.o: src/protocol.h
build/session.o: src/session.c src/session.h src/process.h src/protocol.h src/workspace.h

TEST_CC = ./distx run --verbose cc
TEST_OBJECTS = .distx-test/main.o .distx-test/1.o .distx-test/2.o .distx-test/3.o \
	.distx-test/4.o .distx-test/5.o .distx-test/6.o .distx-test/7.o \
	.distx-test/8.o .distx-test/9.o .distx-test/10.o .distx-test/11.o

.PHONY: test test-sync $(TEST_OBJECTS) clean
test-sync: distx
	sh tests/hosts.sh
	sh tests/sync.sh
	sh tests/storage.sh
	sh tests/workspace.sh
	sh tests/workspace.sh --connected

test: $(TEST_OBJECTS) test-sync test-worker
	$(TEST_CC) $(LDFLAGS) -o .distx-test/check $(TEST_OBJECTS) $(LDLIBS)
	./.distx-test/check

# Recompile the sample every time, keeping just one entry point for the linker.
$(TEST_OBJECTS): tests/test.c distx
	@mkdir -p .distx-test
	@name=$(@F); flag=; if [ "$$name" != main.o ]; then flag="-Dmain=sample_$${name%.o}"; fi; \
		$(TEST_CC) $(CPPFLAGS) $(CFLAGS) $$flag -c tests/test.c -o $@

.distx-test:
	mkdir -p $@

# Keep saved benchmark inputs and measurements in .distx-test subdirectories.
clean:
	$(RM) distx $(OBJECTS) $(ADAPTER_OBJECTS) build/hash.h build/hash.h.tmp build/sync.inc build/sync.inc.tmp build/chunks.so build/distx-worker
	$(RM) test test.o test-arm.o test.bc returned.o
	$(RM) $(TEST_OBJECTS) .distx-test/check
	$(RM) .distx-test/bench-*.o .distx-test/bench-*.c .distx-test/benchmark
