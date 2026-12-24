#!/bin/sh
set -eu
unset MAKEFLAGS MAKELEVEL MFLAGS DISTX_DOWNLOAD_KIB DISTX_REMOTE_CARGO

distx=$PWD/distx
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
export HOME="$tmp/client" WORKER="$tmp/worker" PATH="$tmp/bin:$PATH"
mkdir "$HOME" "$WORKER" "$tmp/bin" "$tmp/project"

# Exercise the real SSH command string and receiver in an isolated home.
cat > "$tmp/bin/ssh" <<'EOF'
#!/bin/sh
set -eu
if [ "$1" = -T ]; then shift; fi
test "$1" = -- && test "$2" = test-host || exit 1
export HOME="$WORKER"
cd "$HOME"
case "$3" in
	"if command"*) exec "$TEST_DISTX" worker ;;
esac
exec sh -c "$3"
EOF
chmod +x "$tmp/bin/ssh"
remote() {
	"$distx" run --verbose --host test-host "$@" 2>"$tmp/log" </dev/null
}

build_remote() {
	"$distx" build --verbose --host test-host "$@" 2>"$tmp/log" </dev/null
}

cd "$tmp/project"
export TEST_BASIS="$PWD/build/delta"
git init -q
printf 'ignored\nbuild/\ntarget/\n' > .gitignore
touch ignored .env
printf 'all:\n\t@cat "data file"\n\t@echo keep > output\n' > Makefile
printf first > 'data file'
remote pwd > "$tmp/result"
test "$(cat "$tmp/result")" = "$WORKER"
test ! -e "$WORKER/.distx"
"$distx" sync --dry-run . > "$tmp/preview"
test "$(wc -l < "$tmp/preview")" -eq 3
test ! -e "$WORKER/.distx"

if [ "${1:-}" = --connected ]; then
	# Count local interpreter launches separately from the SSH worker.
	export TEST_DISTX="$distx" TEST_PYTHON="$(command -v python3)" TEST_TMP="$tmp"
	cat > "$tmp/bin/python3" <<'EOF'
#!/bin/sh
if [ "$HOME" = "$TEST_TMP/client" ] && [ "$1" = -I ]; then
	echo launch >> "$TEST_TMP/launches"
elif [ "$HOME" = "$WORKER" ] && [ "$1" = -I ]; then
	# A per-command supervisor sits between the receiver and each command.
	export TEST_RECEIVER_PID=$$
fi
exec "$TEST_PYTHON" "$@"
EOF
	chmod +x "$tmp/bin/python3"
	"$distx" connect test-host >/dev/null
	trap '"$distx" disconnect test-host >/dev/null; rm -rf "$tmp"' EXIT
fi

remote --adapters make > "$tmp/result"
test "$(cat "$tmp/result")" = first
grep -q '3 sent, 0 unchanged' "$tmp/log"
remote --adapters make > "$tmp/result"
grep -q '0 sent, 3 unchanged' "$tmp/log"
if [ "${1:-}" = --connected ]; then
	grep -q 'Reused workspace manifest' "$tmp/log"
	# A timestamp-only change and an ignored file must leave the digest intact.
	touch 'data file'
	echo ignored > ignored
	remote --adapters make > "$tmp/result"
	grep -q 'Reused workspace manifest' "$tmp/log"
	# An independent sync can replace the worker manifest between requests.
	# The next command should request the full list and execute exactly once.
	for manifest in "$WORKER"/.distx/workspaces/*/manifest.json; do
		cp "$manifest" "$tmp/manifest"
		mv "$tmp/manifest" "$manifest"
	done
	remote --sync sh -c 'echo run >> "$HOME/count"'
	test "$(wc -l < "$WORKER/count")" -eq 1
	if grep -q 'Reused workspace manifest' "$tmp/log"; then exit 1; fi
	remote --adapters make > "$tmp/result"
	grep -q 'Reused workspace manifest' "$tmp/log"
	# A delta based on an invalidated manifest must also retry before execution.
	cp "$manifest" "$tmp/manifest"
	mv "$tmp/manifest" "$manifest"
	printf added > new
	remote --sync sh -c 'cat new && echo run >> "$HOME/count"' > "$tmp/result"
	test "$(cat "$tmp/result")" = added
	test "$(wc -l < "$WORKER/count")" -eq 2
	if grep -q 'Manifest delta' "$tmp/log"; then exit 1; fi
	rm new
	remote --sync sh -c 'test ! -e new'
	grep -q 'Manifest delta: 0 updated, 1 removed' "$tmp/log"
	remote --sync sh -c 'echo "${TEST_RECEIVER_PID:?}"' > "$tmp/pid"
	grep -q 'persistent workspace worker' "$tmp/log"
	status=0
	remote --sync sh -c 'echo diagnostic >&2; exit 42' || status=$?
	test "$status" -eq 42
	grep -q '^diagnostic$' "$tmp/log"
	"$distx" ping test-host >/dev/null
	remote --sync sh -c 'echo "${TEST_RECEIVER_PID:?}"' > "$tmp/pid2"
	cmp "$tmp/pid" "$tmp/pid2"
	# Each caller supplies its own project, Git settings and argument boundaries.
	(
		mkdir "$tmp/second project"
		cd "$tmp/second project"
		git init -q
		echo private > secret
		echo secret > "$tmp/excludes"
		export GIT_CONFIG_COUNT=1 GIT_CONFIG_KEY_0=core.excludesFile GIT_CONFIG_VALUE_0="$tmp/excludes"
		remote --sync sh -c 'test ! -e secret && test "$#" = 2 && test -z "$1" && test "$2" = "x y"' sh '' 'x y'
	)
	remote --adapters make > "$tmp/result"
	test "$(cat "$tmp/result")" = first
	test "$(wc -l < "$tmp/launches")" -eq 1
	printf streaming | "$distx" run --host test-host --sync cat > "$tmp/input"
	test "$(cat "$tmp/input")" = streaming
fi
printf other > 'data file'
remote --adapters make > "$tmp/result"
if grep -q 'Reused workspace manifest' "$tmp/log"; then exit 1; fi
test "$(cat "$tmp/result")" = other
grep -q '1 sent, 2 unchanged' "$tmp/log"
if [ "${1:-}" = --connected ]; then
	grep -q 'Manifest delta: 1 updated, 0 removed' "$tmp/log"
else
	if grep -q 'Manifest delta' "$tmp/log"; then exit 1; fi
fi
remote --sync sh -c 'test ! -e ignored && test ! -e .env && echo changed > "data file"'
remote --sync cat 'data file' > "$tmp/result"
if [ "${1:-}" = --connected ]; then
	grep -q 'Reused workspace manifest' "$tmp/log"
fi
test "$(cat "$tmp/result")" = other
grep -q '0 sent, 2 unchanged, 0 removed, 1 reused by content' "$tmp/log"

# The local manifest must preserve JSON metacharacters, controls, UTF-8
# and names containing bytes outside UTF-8.
odd=$(printf 'quote"\\tab\tnewline\n\303\251\377')
# The same command vector must survive both helper transports, even when
# arguments look like distx options or contain JSON syntax.
remote --sync sh -c 'printf "%s\000" "$@"' sh '' "$odd" --profile --output '' > "$tmp/result"
printf '%s\000' '' "$odd" --profile --output '' > "$tmp/expected"
cmp "$tmp/expected" "$tmp/result"
printf exact > "$odd"
remote --sync cat "$odd" > "$tmp/result"
cmp "$odd" "$tmp/result"
rm "$odd"
remote --sync true
grep -q '1 removed' "$tmp/log"

# Validate every sibling even when its parent and the manifest are reused.
mkdir -p nested/src
printf one > nested/src/a
printf two > nested/src/b
remote --sync sh -c 'printf bad > nested/src/b'
remote --sync cat nested/src/a nested/src/b > "$tmp/result"
test "$(cat "$tmp/result")" = onetwo
grep -q '0 sent, 4 unchanged, 0 removed, 1 reused by content' "$tmp/log"
remote --sync sh -c 'mv nested/src nested/old'
remote --sync cat nested/src/a nested/src/b > "$tmp/result"
test "$(cat "$tmp/result")" = onetwo
grep -q '0 sent, 3 unchanged, 0 removed, 2 reused by content' "$tmp/log"
rm -r nested
remote --sync sh -c 'test ! -e nested/src'

mv 'data file' renamed
remote --sync sh -c 'test ! -e "data file" && test -e output && test -e renamed'
grep -q '0 sent, 2 unchanged, 1 removed, 1 reused by content' "$tmp/log"
if [ "${1:-}" = --connected ]; then
	grep -q 'Manifest delta: 1 updated, 1 removed' "$tmp/log"
fi
printf '#!/bin/sh\ncat\nexit 23\n' > script
chmod +x script
status=0
"$distx" run --host test-host --sync ./script < "$distx" > "$tmp/result" || status=$?
test "$status" -eq 23
cmp "$distx" "$tmp/result"
printf 'all:\n\t@echo plain\n' > "$WORKER/Makefile"
remote make > "$tmp/result"
test "$(cat "$tmp/result")" = plain
if grep -q 'Sync:' "$tmp/log"; then exit 1; fi
remote --adapters --no-sync make > "$tmp/result"
test "$(cat "$tmp/result")" = plain
if grep -q 'Sync:' "$tmp/log"; then exit 1; fi

# Preview and transfer share the same literal, project-relative selection.
(
	mkdir -p "$tmp/filters/build" "$tmp/filters/src" "$tmp/filters/src2"
	cd "$tmp/filters"
	printf library > build/libfoo.a
	printf public > src/main
	printf private > 'src/local notes'
	printf unrelated > src2/other
	printf secret > .env
	"$distx" sync --dry-run --include src/ --include ./build --exclude 'src/local notes' . > "$tmp/preview"
	cut -c67- "$tmp/preview" > "$tmp/paths"
	printf 'build/libfoo.a\nsrc/main\n' | cmp - "$tmp/paths"
	remote --include src --include build/libfoo.a --exclude 'src/local notes' \
		sh -ec 'test ! -e src2; test ! -e "src/local notes"; cat build/libfoo.a src/main' > "$tmp/result"
	test "$(cat "$tmp/result")" = librarypublic
	for invalid in ../foo /tmp src/../main .env missing; do
		if remote --include "$invalid" true; then exit 1; fi
	done
	if remote --tracked true; then exit 1; fi
	if remote --no-sync --include src true; then exit 1; fi
	git init -q
	git add src/main build/libfoo.a
	printf updated > src/main
	"$distx" build --tracked --exclude build --host test-host --report-only \
		sh -ec 'test ! -e build/libfoo.a; test ! -e "src/local notes"; cat src/main' \
		</dev/null > "$tmp/result" 2> "$tmp/log"
	test "$(cat "$tmp/result")" = updated
	printf 'src2/\n' > .gitignore
	if remote --include src2 true; then exit 1; fi
)

(
	mkdir "$tmp/history"
	cd "$tmp/history"
	# A name-only suggestion from the previous request must not leak into
	# generic output discovery on the same persistent connection.
	build_remote --adapters sh -c 'test -e old.jar || echo hint > old.jar'
	test -f old.jar
	rm old.jar
	build_remote sh -c 'test -e old.jar || echo hint > old.jar'
	test ! -e old.jar
)

# Discovery runs arbitrary commands and reports only changes made after sync.
(
	mkdir "$tmp/discovery"
	cd "$tmp/discovery"
	discover() {
		"$distx" build --report-only --host test-host "$@" >"$tmp/result" 2>"$tmp/log" </dev/null
	}
	printf input > source
	cat > custom-tool <<'EOF'
#!/bin/sh
set -eu
cat source
mkdir -p build/nested target
printf '%s' "$1" > "build/nested/out file"
touch target/empty
ln -s .. build/loop
mkfifo build/pipe
EOF
	chmod +x custom-tool
	discover ./custom-tool 'first value'
	test "$(cat "$tmp/result")" = input
	test ! -e build && test ! -e target
	printf '%s\n' '[distx] Created build/nested/out file' '[distx] Created target/empty' > "$tmp/expected"
	diff -u "$tmp/expected" "$tmp/log"
	printf changed > source
	discover cat source
	test "$(cat "$tmp/result")" = changed
	grep -qxF '[distx] No file changes' "$tmp/log"
	status=0
	discover sh -c 'printf second > "build/nested/out file"; rm target/empty; exit 37' || status=$?
	test "$status" = 37
	printf '%s\n' '[distx] Modified build/nested/out file' '[distx] Removed target/empty' > "$tmp/expected"
	diff -u "$tmp/expected" "$tmp/log"
	discover touch "$(printf 'line\nbreak')"
	grep -qxF '[distx] Created "line\nbreak"' "$tmp/log"
	if discover --output result true; then exit 1; fi
	if discover --reuse-output result true; then exit 1; fi
	if discover --no-sync true; then exit 1; fi
	"$distx" build --host localhost cp source local 2>"$tmp/log"
	grep -qxF '[distx] Created local' "$tmp/log"
	cmp source local
)

# An unknown tool can publish products without declaring their names.
(
	mkdir "$tmp/auto"
	cd "$tmp/auto"
	auto() {
		"$distx" build --adapters --verbose --host test-host "$@" >"$tmp/result" 2>"$tmp/log" </dev/null
	}
	printf first > input
	cat > maker <<'EOF'
#!/bin/sh
set -eu
if cmp -s input tool; then echo cached; exit 0; fi
mkdir -p build/obj target/deps .cache
cp input tool
chmod +x tool
printf '\000asmtest' > build/module
printf '\000asmtest' > web
printf '\177ELF\002\001\000\000\000\000\000\000\000\000\000\000\001\000' > relocatable
chmod +x relocatable
printf archive > build/libsample.a
printf log > build/log.txt
for name in build/obj/helper target/deps/helper .cache/helper build/test.o; do
	cp tool "$name"
	chmod +x "$name"
done
ln -sf tool link
EOF
	chmod +x maker
	auto ./maker
	cmp input tool
	test -x tool
	test ! -e relocatable
	test ! -x web
	cmp web build/module
	test "$(cat build/libsample.a)" = archive
	test ! -e build/log.txt && test ! -e build/test.o && test ! -e build/obj
	test ! -e target && test ! -e .cache && test ! -L link && test ! -e link
	auto ./maker
	grep -q '0 sent,' "$tmp/log"
	grep -q 'download skipped' "$tmp/log"
	rm tool
	auto ./maker
	grep -qx cached "$tmp/result"
	cmp input tool
	printf second > input
	auto ./maker
	cmp input tool
	status=0
	auto sh -c 'echo bad > tool; exit 19' || status=$?
	test "$status" = 19
	cmp input tool
	auto --output build/log.txt sh -c 'cp tool other; chmod +x other'
	test "$(cat build/log.txt)" = log
	test ! -e other
	auto true
	grep -q 'No build products detected' "$tmp/log"
	printf edited > tool
	if auto ./maker; then exit 1; fi
	grep -q '0 sent,' "$tmp/log"
	grep -q 'refusing to overwrite unverified local output: tool' "$tmp/log"
	test "$(cat tool)" = edited
	printf mine > build/libsample.a
	if auto sh -c 'echo new > build/libsample.a'; then exit 1; fi
	grep -q 'refusing to overwrite unverified local output' "$tmp/log"
	test "$(cat build/libsample.a)" = mine
)

# Keep command stdout separate from binary files. Preserve the previous output on failure.
"$distx" run --host test-host --output 'build/my file' sh -c \
	'mkdir -p build && cat > "build/my file" && printf "done" && cat "build/my file"' \
	< "$distx" > "$tmp/result"
cmp "$distx" 'build/my file'
(printf done; cat "$distx") | cmp - "$tmp/result"
# The second build must leave the local file in place without transferring it.
ln 'build/my file' "$tmp/original"
remote --output 'build/my file' true
grep -q 'download skipped' "$tmp/log"
test 'build/my file' -ef "$tmp/original"
if [ "${1:-}" = --connected ]; then
	grep -q 'Sync and build sent in one request' "$tmp/log"
	# A missing local copy still allows one request. Empty stdin must result
	# in EOF for the command without consuming the next request.
	remote --output build/check sh -c 'cat > build/check'
	grep -q 'Sync and build sent in one request' "$tmp/log"
	test ! -s build/check
	printf update > extra
	remote --output build/check cp extra build/check
	grep -q '1 sent,' "$tmp/log"
	if grep -q 'sent in one request' "$tmp/log"; then exit 1; fi
	cmp extra build/check
	mv extra "$tmp/removed"
	remote --output build/check sh -c 'test ! -e extra && echo rebuilt > build/check'
	grep -q '1 removed' "$tmp/log"
	grep -q 'Sync and build sent in one request' "$tmp/log"
	test "$(cat build/check)" = rebuilt
else
	if grep -q 'sent in one request' "$tmp/log"; then exit 1; fi
fi
# Only a connected worker can reuse a fingerprint across requests.
remote --output 'build/my file' true
remote --output 'build/my file' true
if [ "${1:-}" = --connected ]; then
	grep -q 'Reused fingerprint for build/my file' "$tmp/log"
	grep -q 'Reused worker chunk signatures for build/my file' "$tmp/log"
	# Cycle through eight different contents. The oldest worker entry must
	# be sent again on its first use, then referenced on the following build.
	for n in 1 2 3 4 5 6 7 8; do
		echo "$n" > build/evict
		remote --output build/evict sh -c 'echo "$1" > build/evict' sh "$n"
	done
	remote --output 'build/my file' true
	if grep -q 'Reused worker chunk signatures' "$tmp/log"; then exit 1; fi
	remote --output 'build/my file' true
	grep -q 'Reused worker chunk signatures for build/my file' "$tmp/log"
else
	if grep -Eq 'Reused fingerprint|Reused worker chunk signatures' "$tmp/log"; then exit 1; fi
fi

# Same-size edits must invalidate the cache even if mtime is restored.
touch -r 'build/my file' "$tmp/timestamp"
printf 'X' | dd of='build/my file' bs=1 count=1 conv=notrunc 2>/dev/null
touch -r "$tmp/timestamp" 'build/my file'
remote --output 'build/my file' true
if grep -q 'Reused fingerprint' "$tmp/log"; then exit 1; fi
grep -q 'Retrieved build/my file' "$tmp/log"
cmp "$distx" 'build/my file'
# Match executable permissions even when the bytes are identical.
remote --output 'build/my file' true
chmod +x 'build/my file'
remote --output 'build/my file' true
test ! -x 'build/my file'
if grep -q 'Reused fingerprint' "$tmp/log"; then exit 1; fi
status=0
remote --output 'build/my file' sh -c 'echo bad > "build/my file"; exit 37' || status=$?
test "$status" -eq 37
cmp "$distx" 'build/my file'
if remote --output build/missing true; then exit 1; fi
if remote --output ../outside true; then exit 1; fi
if remote --output build/link ln -s /etc/passwd build/link; then exit 1; fi
ln -s "$tmp" local-link
if remote --output local-link/outside true; then exit 1; fi
test ! -e "$tmp/outside"
if remote --no-sync --output file true; then exit 1; fi

# Failed targets must not be eligible for a later up-to-date build.
(
	mkdir "$tmp/retry"
	cd "$tmp/retry"
	printf 'result: input\n\tcp input result\n\tgrep -q good result\n' > Makefile
	printf good > input
	remote --output result make
	if remote --output result false; then exit 1; fi
	remote --output result true
	printf broken > input
	if remote --output result make -B; then exit 1; fi
	if remote --output result make; then exit 1; fi
	test "$(cat result)" = good
	printf good-again > input
	remote --output result make
	cmp input result
)

# Profiling is per invocation. Keep timings out of command stdout and files.
"$distx" run --profile --host test-host --output build/profile sh -c \
	'printf result; cat > build/profile' < "$distx" > "$tmp/result" 2>"$tmp/log"
test "$(cat "$tmp/result")" = result
cmp "$distx" build/profile
for stage in 'Local workspace scan' 'Workspace sync' 'Worker input validation' 'Remote command' \
	'Worker cache lookup' 'Worker input receive' 'Worker cache publication' 'Worker tree installation' \
	'Output retrieval (wall)' 'Worker chunking and matching' 'Worker compression' \
	'Client output read' 'Local reconstruction and verification'; do
	grep -Fq "$stage" "$tmp/log"
done
remote --profile --output build/profile true
grep -q 'Worker output check' "$tmp/log"
grep -q 'download skipped' "$tmp/log"
if grep -q 'Client output read' "$tmp/log"; then exit 1; fi
status=0
remote --profile --sync sh -c 'exit 39' || status=$?
test "$status" -eq 39
grep -q 'Remote command:' "$tmp/log"
remote --sync true
if grep -q 'Remote command:' "$tmp/log"; then exit 1; fi

# Compress repetitive blocks and pass incompressible bytes through verbatim.
dd if=/dev/zero of=payload bs=65536 count=2 2>/dev/null
printf 'tail' >> payload
DISTX_COMPRESS=1 remote --output build/packed cp payload build/packed
if python3 -I -c 'from compression import zstd' 2>/dev/null; then
	grep -q 'Full-file compression: zstd' "$tmp/log"
else
	grep -q 'Full-file compression: zlib' "$tmp/log"
fi
cmp payload build/packed
grep -Eq 'Uploaded [0-9]{1,4} bytes for 131076 bytes' "$tmp/log"
grep -Eq 'Retrieved build/packed \([0-9]{1,4} bytes transferred' "$tmp/log"
# BLAKE3 clients include a portable SHA-256 checksum for the worker.
upload=65540
if "$distx" --help | grep -q BLAKE3; then upload=65572; fi
dd if=/dev/urandom of=payload bs=65536 count=1 2>/dev/null
remote --output build/raw cp payload build/raw
cmp payload build/raw
grep -q "Uploaded $upload bytes for 65536 bytes" "$tmp/log"
dd if=/dev/zero of=payload bs=65536 count=1 2>/dev/null
if DISTX_DOWNLOAD_KIB=-1 remote --output build/plain cp payload build/plain; then
	exit 1
fi
grep -q 'DISTX_DOWNLOAD_KIB must be' "$tmp/log"
DISTX_DOWNLOAD_KIB=000192 DISTX_COMPRESS=0 remote --profile --output build/plain cp payload build/plain
grep -q 'Artifact download limit: 192 KiB/s' "$tmp/log"
grep -q 'Full-file compression: off' "$tmp/log"
grep -q "Uploaded $upload bytes for 65536 bytes" "$tmp/log"
cmp payload build/plain

# A moved block, a repeated block and a new tail all use the old file as a basis.
python3 -c 'import sys; sys.stdout.buffer.write(b"A"*16384 + b"B"*16384 + b"C"*16384)' > payload
remote --output build/delta cp payload build/delta
remote --output build/delta true
python3 -c 'import sys; sys.stdout.buffer.write(b"B"*16384 + b"A"*16384 + b"B"*16384 + b"tail")' > payload
DISTX_DOWNLOAD_KIB=0 DISTX_COMPRESS=0 remote --profile --output build/delta cp payload build/delta
if grep -q 'Artifact download limit' "$tmp/log"; then exit 1; fi
grep -q 'Worker compression: 0.00 ms' "$tmp/log"
grep -q '116 bytes transferred for 49156 bytes, 49152 reused locally' "$tmp/log"
if [ "${1:-}" = --connected ]; then
	grep -q 'Reused fingerprint for build/delta' "$tmp/log"
	grep -q 'Reused worker chunk signatures for build/delta' "$tmp/log"
fi
cmp payload build/delta

# A local edit after the client advertises its blocks must not install a bad file.
if remote --output build/delta sh -c '
	printf X | dd of="$TEST_BASIS" bs=1 seek=24576 count=1 conv=notrunc 2>/dev/null
	printf new >> build/delta
'; then exit 1; fi
grep -q 'checksum mismatch' "$tmp/log"
test "$(wc -c < build/delta)" -eq 49156
test "$(dd if=build/delta bs=1 skip=24576 count=1 2>/dev/null)" = X
printf short > payload
remote --output build/delta cp payload build/delta
cmp payload build/delta
: > payload
remote --output build/delta cp payload build/delta
test ! -s build/delta

# A full download can verify successfully even if it never reads the old bytes.
# The fake worker can edit the client's file while the build is running.
for change in edit delete create; do
	if remote --output build/delta sh -c '
		case "$1" in
			delete) rm "$TEST_BASIS" ;;
			*) printf local > "$TEST_BASIS" ;;
		esac
		printf downloaded > build/delta
	' sh "$change"; then exit 1; fi
	grep -Eq '(local output changed during build|refusing to overwrite unverified local output): build/delta' "$tmp/log"
	if [ "$change" = delete ]; then
		test ! -e build/delta
	else
		test "$(cat build/delta)" = local
	fi
done

# Insert eight bytes near the start. Later matching chunks are now unaligned.
python3 -c 'import random, sys; sys.stdout.buffer.write(random.Random(42).randbytes(128 * 1024))' > payload
remote --output build/shifted cp payload build/shifted
printf '12345678' > "$tmp/prefix"
cat "$tmp/prefix" payload > "$tmp/changed"
cp "$tmp/changed" payload
remote --output build/shifted cp payload build/shifted
cmp payload build/shifted
grep -Eq '1[0-9]{5} reused locally' "$tmp/log"

# The old remote output must survive an in-place rewrite as a patch basis.
printf 'first' | dd of=payload bs=1 seek=200 conv=notrunc 2>/dev/null
DISTX_COMPRESS=1 remote --profile --output build/shifted sh -c 'cat payload > build/shifted'
grep -Eq 'Patched [1-9][0-9]* bytes of build/shifted' "$tmp/log"
grep -q 'Worker snapshot' "$tmp/log"
cmp payload build/shifted

# Missing, stale and disabled bases must still return verified literal chunks.
for reason in missing stale disabled; do
	case "$reason" in
		missing) remote --sync rm build/shifted ;;
		stale) remote --sync sh -c 'printf stale | dd of=build/shifted bs=1 conv=notrunc 2>/dev/null' ;;
	esac
	printf '%s' "$reason" | dd of=payload bs=1 seek=200 conv=notrunc 2>/dev/null
	if [ "$reason" = disabled ]; then
		DISTX_COMPRESS=0 remote --output build/shifted cp payload build/shifted
	else
		DISTX_COMPRESS=1 remote --output build/shifted cp payload build/shifted
	fi
	if grep -q 'Patched ' "$tmp/log"; then exit 1; fi
	cmp payload build/shifted
done

# Cargo may first report an output after the command. A conflict on the
# second binary must leave the first one untouched too.
mkdir -p target/debug
cat > cargo <<'EOF'
#!/bin/sh
mkdir -p target/debug
for name in first second; do
	printf remote > "target/debug/$name"
	printf '{"reason":"compiler-artifact","target":{"kind":["bin"]},"executable":"%s/target/debug/%s"}\n' "$PWD" "$name"
done
printf local > "${TEST_BASIS%/build/delta}/target/debug/second"
EOF
chmod +x cargo
if build_remote --adapters ./cargo build; then exit 1; fi
grep -q 'refusing to overwrite unverified local output: target/debug/second' "$tmp/log"
test ! -e target/debug/first
test "$(cat target/debug/second)" = local
test "$(ls -A target/debug)" = second
rm cargo

# Select the wrapper by SSH host on every request, including connected builds.
mkdir -p "$HOME/.distx"
config="$HOME/.distx/cargo.json"
cat > "$tmp/bin/cargo" <<'EOF'
#!/bin/sh
echo native
EOF
cat > "$tmp/bin/cross cargo" <<'EOF'
#!/bin/sh
set -eu
case "$1" in
	check) printf '%s\n' "$2" ;;
	build)
		if [ "$#" -eq 3 ]; then
			test "$2" = --message-format=json-render-diagnostics
			shift
		fi
		test "$2" = --release
		mkdir -p target/arm64/release
		printf cross > target/arm64/release/example
		printf '{"reason":"compiler-artifact","target":{"kind":["bin"]},"executable":"%s/target/arm64/release/example"}\n' "$PWD"
		;;
	*) exit 1 ;;
esac
EOF
chmod +x "$tmp/bin/cargo" "$tmp/bin/cross cargo"
printf '{"other":"missing"}\n' > "$config"
test "$(remote --adapters cargo check)" = native
printf '{"test-host":"%s/bin/cross cargo"}\n' "$tmp" > "$config"
# Discovery leaves even Cargo's reported binaries on the worker.
"$distx" build --adapters --report-only --host test-host cargo build --release </dev/null >"$tmp/result" 2>"$tmp/log"
grep -q 'compiler-artifact' "$tmp/result"
grep -qxF '[distx] Created target/arm64/release/example' "$tmp/log"
test ! -e target/arm64/release/example
remote --adapters cargo build --release > "$tmp/result"
grep -q 'compiler-artifact' "$tmp/result"
test ! -e target/arm64/release/example
"$distx" build --adapters --host test-host cargo build --release </dev/null >"$tmp/result" 2>"$tmp/log"
test "$(cat target/arm64/release/example)" = cross
test "$(remote --adapters cargo check 'two words')" = 'two words'
test "$(remote --adapters "$tmp/bin/cargo" check)" = native
test "$(remote --adapters cargo run)" = native
test "$("$distx" run --adapters --host localhost cargo check)" = native
test "$(DISTX_REMOTE_CARGO=cargo remote --adapters cargo check)" = native
printf '{\n' > "$config"
test "$(remote --sync cargo check)" = native
test "$(build_remote cargo build --release)" = native
if remote --adapters cargo check; then exit 1; fi
grep -q 'cargo.json' "$tmp/log"
printf '{"test-host":null}\n' > "$config"
if remote --adapters cargo check; then exit 1; fi
grep -q 'cargo.json' "$tmp/log"
if [ "${1:-}" = --connected ]; then
	grep -q 'persistent workspace worker' "$tmp/log"
fi
rm "$config" "$tmp/bin/cargo" "$tmp/bin/cross cargo"

# Cargo reports fresh binaries even on a cached rebuild.
if command -v cargo >/dev/null && command -v rustc >/dev/null; then
	mkdir src
	printf '[package]\nname = "distx-example"\nversion = "0.1.0"\nedition = "2021"\n' > Cargo.toml
	printf 'fn main() { println!("returned"); }\n' > src/main.rs
	build_remote --adapters cargo build --offline
	test "$(target/debug/distx-example)" = returned
	build_remote --adapters cargo build --offline
	grep -q 'Unchanged target/debug/distx-example' "$tmp/log"
	if [ "${1:-}" = --connected ]; then
		build_remote --adapters cargo build --offline
		grep -q 'Reused worker chunk signatures for target/debug/distx-example' "$tmp/log"
	fi
	mv target/debug/distx-example "$tmp/first"
	build_remote --adapters cargo build --offline
	cmp "$tmp/first" target/debug/distx-example
fi

(
	# Cancelling the CLI must prevent a late result replacing a local file.
	printf original > build/cancelled
	"$distx" run --host test-host --output build/cancelled sh -c '
		touch "$HOME/started"
		for i in 1 2 3 4 5 6 7 8 9 10; do
			test -e "$HOME/release" && break
			sleep 1
		done
		mkdir -p build && printf late > build/cancelled
	' </dev/null 2>"$tmp/log" &
	job=$!
	for i in 1 2 3 4 5; do
		test -e "$WORKER/started" && break
		sleep 1
	done
	test -e "$WORKER/started"
	kill "$job"
	wait "$job" || :
	touch "$WORKER/release"

	remote --sync true
	test "$(cat build/cancelled)" = original
	if [ "${1:-}" = --connected ]; then
		grep -q 'persistent workspace worker' "$tmp/log"
	fi
)

# Reuse is explicit and limited to consecutive successes on the same worker.
(
	mkdir "$tmp/reuse"
	cd "$tmp/reuse"
	printf 'all:\n\t@echo ran\n\t@cat input.h > result\n' > Makefile
	printf first > input.h
	build_result() {
		remote --adapters --reuse-output result make "$@" > "$tmp/result"
		test "$(cat "$tmp/result")" = ran
		cmp input.h result
	}
	build_result
	remote --profile --reuse-output result make > "$tmp/result"
	if [ "${1:-}" = --connected ]; then
		test ! -s "$tmp/result"
		grep -q 'Reused result (command skipped)' "$tmp/log"
		if grep -q 'Remote command:' "$tmp/log"; then exit 1; fi
	else
		test "$(cat "$tmp/result")" = ran
	fi
	printf other > input.h
	build_result
	build_result VAR=changed
	build_result
	printf wrong > result
	build_result
	rm result
	build_result
	for tree in "$WORKER"/.distx/workspaces/*/tree; do
		if test -f "$tree/input.h"; then
			printf wrong > "$tree/result"
			build_result
			printf wrong > "$tree/input.h"
			build_result
		fi
	done
	build_result -sB
	build_result -sB
	remote --output result make > "$tmp/result"
	test "$(cat "$tmp/result")" = ran
	build_result
	"$distx" run --host test-host --reuse-output result make < input.h > "$tmp/result"
	test "$(cat "$tmp/result")" = ran
	build_result
	if remote --reuse-output result false; then exit 1; fi
	build_result
)

# A retargeted input must change the command's view in the same workspace.
(
	mkdir -p "$tmp/link-project/versions" "$tmp/link-project/include"
	cd "$tmp/link-project"
	printf v1 > versions/v1
	printf v2 > versions/v2
	ln -s ../versions/v1 include/current
	test "$(remote --sync sh -ec 'test -L include/current && cat include/current')" = v1
	rm include/current
	ln -s ../versions/v2 include/current
	test "$(remote --sync sh -ec 'test "$(readlink include/current)" = ../versions/v2 && cat include/current')" = v2
	remote --sync sh -ec 'rm include/current && ln -s /missing include/current'
	test "$(remote --sync cat include/current)" = v2
	rm include/current
	ln -s ../../outside include/current
	remote --sync sh -ec 'test ! -L include/current && test ! -e include/current'
)

# Failed transfers must not launch a command or follow remote directory symlinks.
if [ "${1:-}" != --connected ]; then
	remote --sync sh -c 'ln -s "$HOME" unsafe'
fi
mkdir unsafe
touch unsafe/outside
if [ "${1:-}" = --connected ]; then
	remote --sync sh -c 'mv unsafe original && ln -s "$HOME" unsafe'
fi
if remote --sync sh -c 'touch "$HOME/ran"'; then exit 1; fi
test ! -e "$WORKER/outside"
test ! -e "$WORKER/ran"

if [ "${1:-}" = --connected ]; then
	# Recover from a failed request without terminating the C session.
	"$distx" ping test-host >/dev/null
	# Losing the workspace receiver must retire its partial stream. A retry
	# should use a fresh receiver without disconnecting the main session.
	(
		mkdir "$tmp/recovery"
		cd "$tmp/recovery"
		echo good > input
		remote --output result sh -ec 'cp input result; echo "${TEST_RECEIVER_PID:?}"' > "$tmp/pid"
		if remote --output result sh -ec '
			echo partial > result
			kill -KILL "${TEST_RECEIVER_PID:?}"
			sleep 5
		'; then exit 1; fi
		cmp input result
		echo new > input
		remote --output result sh -ec 'test ! -e result; cp input result; echo "${TEST_RECEIVER_PID:?}"' > "$tmp/retry-pid"
		grep -q 'persistent workspace worker' "$tmp/log"
		test "$(cat "$tmp/pid")" != "$(cat "$tmp/retry-pid")"
		cmp input result
		"$distx" ping test-host >/dev/null
	)
	"$distx" disconnect test-host >/dev/null
	trap 'rm -rf "$tmp"' EXIT
	test ! -e "$HOME/.distx/test-host.sock"
fi
