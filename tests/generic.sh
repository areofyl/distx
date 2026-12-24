#!/bin/sh
set -eu
unset DISTX_DOWNLOAD_KIB
distx=$PWD/distx
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
mkdir "$tmp/bin" "$tmp/client" "$tmp/worker" "$tmp/project"
export HOME="$tmp/client" WORKER="$tmp/worker" PATH="$tmp/bin:$PATH" TEST_DISTX="$distx"
cat > "$tmp/bin/ssh" <<'SH'
#!/bin/sh
set -eu
if [ "$1" = -T ]; then shift; fi
test "$1" = -- && test "$2" = example || exit 1
if test -f "$WORKER/replacement"; then
	mv "$WORKER/replacement" input
fi
export HOME="$WORKER"
cd "$HOME"
case "$3" in
	"if command"*) exec "$TEST_DISTX" worker ;;
esac
exec sh -c "$3"
SH
chmod +x "$tmp/bin/ssh"
cd "$tmp/project"
mkdir -p target build
printf first > target/input.rlib
printf second > build/input.class
printf private > .env
# Even a known tool name must be usable by an unrelated project.
cat > "$tmp/bin/cargo" <<'SH'
#!/bin/sh
set -eu
test "$#" -eq 1
test "$1" = build
test ! -e .env
test ! -e omitted
mkdir -p node_modules
cat target/input.rlib build/input.class > node_modules/result.pyc
chmod +x node_modules/result.pyc
printf metadata > report.jar
SH
chmod +x "$tmp/bin/cargo"
export DISTX_REMOTE_CARGO=/must/not/be/used
touch omitted
(
	mkdir "$tmp/list project"
	cd "$tmp/list project"
	git init -q
	mkdir sub sub.x
	printf 'ignored\n' > .gitignore
	touch ignored .env sub.x/other
	printf right > 'sub/a file'
	printf value > extra
	ln -s extra link
	ln -s "no such file" dangling
	ln -s .. sub/loop
	ln -s extra ignored-link
	echo ignored-link >> .gitignore
	for format in hashes paths; do
		set --
		if test "$format" = paths; then set -- --print0; fi
		"$distx" sync --dry-run "$@" . > "$tmp/with-links" 2> "$tmp/warnings"
		printf '%s\n' '[distx] Skipped symlink "dangling" -> "no such file"' \
			'[distx] Skipped symlink "sub/loop" -> ".."' > "$tmp/expected"
		sed 's/$/ (target must resolve to a synced regular file inside the project)/' "$tmp/expected" | cmp - "$tmp/warnings"
		"$distx" sync --dry-run "$@" --exclude dangling --exclude sub/loop . \
			> "$tmp/without-links" 2> "$tmp/warnings"
		cmp "$tmp/with-links" "$tmp/without-links"
		test ! -s "$tmp/warnings"
	done
	"$distx" sync --dry-run --print0 --include extra --include link . > "$tmp/names"
	printf 'extra\0link\0' | cmp - "$tmp/names"
	if "$distx" sync --dry-run --include link . > "$tmp/names" 2> "$tmp/warnings"; then exit 1; fi
	test ! -s "$tmp/names"
	git add link
	"$distx" sync --dry-run --tracked . > "$tmp/names" 2> "$tmp/warnings"
	test ! -s "$tmp/names"
	grep -Fq 'Skipped symlink "link" -> "extra" (target must resolve' "$tmp/warnings"
	list=$tmp/inputs
	printf 'sub/a file\nextra\nsub/a file' > "$list"
	"$distx" sync --dry-run --inputs-from "$list" . > "$tmp/subset"
	test "$(wc -l < "$tmp/subset")" -eq 2
	"$distx" sync --dry-run --print0 --inputs-from "$list" . > "$tmp/names"
	printf 'extra\0sub/a file\0' > "$tmp/expected"
	cmp "$tmp/expected" "$tmp/names"
	(
		mkdir "$tmp/unusual"
		cd "$tmp/unusual"
		name=$(printf 'two\nlines')
		touch "$name" .env
		"$distx" sync --dry-run --print0 . > "$tmp/names"
		printf '%s\0' "$name" > "$tmp/expected"
		cmp "$tmp/expected" "$tmp/names"
	)
	"$distx" run --host example --inputs-from "$list" sh -ec \
		'test ! -e sub.x/other; cat "sub/a file" extra' </dev/null > "$tmp/value"
	test "$(cat "$tmp/value")" = rightvalue
	for bad in '' ignored .env link sub missing ../value /etc/passwd; do
		printf '%s\n' "$bad" > "$list"
		if "$distx" sync --dry-run --inputs-from "$list" . 2>"$tmp/log"; then exit 1; fi
	done
	printf 'extra\000ignored\n' > "$list"
	if "$distx" sync --dry-run --inputs-from "$list" . 2>"$tmp/log"; then exit 1; fi
	printf 'extra\n' > "$list"
	for flags in '--tracked' '--exclude extra' '--include sub'; do
		if "$distx" sync --dry-run --inputs-from "$list" $flags . 2>"$tmp/log"; then exit 1; fi
	done
	if test "$(uname -s)" = Linux; then
		# A trace through a relative link must replay with the original layout.
		ln -s '../sub/a file' sub.x/current
		ln -s sub.x/current chain
		ln -s ignored hidden
		ln -s .env private
		ln -s "$PWD/extra" absolute
		ln -s ../inputs outside
		"$distx" record-inputs "$tmp/links" sh -ec '
			cat sub.x/current sub.x/current link >/dev/null
			for name in chain hidden private absolute outside dangling sub/loop ignored-link; do
				test -L "$name"
			done
		'
		printf '%s\n' extra link 'sub.x/current' 'sub/a file' > "$tmp/expected"
		cmp "$tmp/expected" "$tmp/links"
		"$distx" run --inputs-from "$tmp/links" --host example sh -ec '
			test -L sub.x/current
			test -L link
			cat sub.x/current link
		' </dev/null > "$tmp/value"
		test "$(cat "$tmp/value")" = rightvalue
		printf stdin | "$distx" record-inputs "$tmp/reads" sh -ec \
			'cat ignored .env "sub/a file" "sub/a file" > generated; cat generated -' > "$tmp/read"
		test "$(cat "$tmp/read")" = rightrightstdin
		test "$(cat "$tmp/reads")" = 'sub/a file'
		"$distx" run --inputs-from "$tmp/reads" --host example sh -ec \
			'test ! -e extra; test ! -e generated; test -f "sub/a file"' </dev/null
		# No reads of the inputs. Follow nested commands and relative *at calls.
		"$distx" record-inputs "$tmp/checks" sh -ec '
			test -f ignored && test -f .env && test ! -e absent
			(cd sub && test -f ../extra && test -f "$PWD/../extra") &
			pid=$!
			python3 -I -c "import os
fd = os.open(\"sub\", os.O_DIRECTORY)
assert os.access(\"a file\", os.R_OK, dir_fd=fd)
os.stat(\"a file\", dir_fd=fd)"
			wait "$pid"
		'
		printf 'extra\nsub/a file\n' > "$tmp/expected"
		cmp "$tmp/expected" "$tmp/checks"
		"$distx" run --inputs-from "$tmp/checks" --host example sh -ec \
			'test -f extra; test -f "sub/a file"; test ! -e sub.x/other' </dev/null
		if "$distx" record-inputs "$tmp/killed" sh -c 'test -f extra; kill -TERM $$'; then
			exit 1
		else
			test "$?" -eq 143
		fi
		test ! -e "$tmp/killed"

		if "$distx" record-inputs "$tmp/reads" touch clobber; then exit 1; fi
		test ! -e clobber
		if "$distx" record-inputs "$tmp/failed" sh -c 'cat extra; exit 42'; then
			exit 1
		else
			test "$?" -eq 42
		fi
		test ! -e "$tmp/failed"
	fi
)
if [ "$1" = 0 ]; then
	"$distx" --help | grep -q 'Generic-only build'
	if LC_ALL=C grep -aEq 'DISTX_REMOTE_(CC|CARGO)|json-render-diagnostics|node_modules' "$distx"; then
		echo "Unexpected bundled tool adapter" >&2
		exit 1
	fi
	if "$distx" run --adapters --host localhost true 2>"$tmp/log"; then exit 1; fi
	grep -q 'unavailable' "$tmp/log"
else
	for flags in '--generic --adapters' '--adapters --generic'; do
		if "$distx" build $flags --host localhost true 2>"$tmp/log"; then exit 1; fi
		grep -q 'mutually exclusive' "$tmp/log"
	done
	"$distx" sync --dry-run --adapters --exclude omitted . > "$tmp/filtered"
	test ! -s "$tmp/filtered"
fi

"$distx" sync --dry-run --exclude omitted . > "$tmp/preview"
"$distx" sync --dry-run --generic --exclude omitted . > "$tmp/explicit"
cmp "$tmp/preview" "$tmp/explicit"
test "$(wc -l < "$tmp/preview")" -eq 2
grep -q '  build/input.class$' "$tmp/preview"
grep -q '  target/input.rlib$' "$tmp/preview"
"$distx" build --exclude omitted --host example cargo build </dev/null 2>"$tmp/log"
test -x node_modules/result.pyc
test "$(cat node_modules/result.pyc)" = firstsecond
test ! -e report.jar

# A generator may replace a file with the same size and timestamp after scanning.
(
	mkdir "$tmp/replaced"
	cd "$tmp/replaced"
	printf old > input
	printf new > "$WORKER/replacement"
	touch -r input "$WORKER/replacement"
	if "$distx" run --sync --host example cat input </dev/null 2>"$tmp/log"; then exit 1; fi
	grep -q 'changed during scan: input' "$tmp/log"
	printf old > input
	"$distx" run --sync --host example cat input </dev/null >"$tmp/result"
	cmp input "$tmp/result"
)

# One upload per distinct input. A cache hit must still install a fresh,
# independently writable file with the mode requested by this path.
content_inputs() (
	mkdir "$tmp/$1"
	cd "$tmp/$1"
	sync_inputs() {
		"$distx" run --host example --verbose --output result sh -ec "$1" </dev/null 2>"$tmp/log"
		cmp data result
		grep -q "$2" "$tmp/log"
	}
	printf initial > data
	cp data script
	chmod +x script
	sync_inputs 'test -x script; test ! -x data; echo changed > script; cp data result' \
		"$2 sent, 0 unchanged, 0 removed, $((2 - $2)) reused by content"
	sync_inputs 'cmp data script; cp script result' '0 sent, 1 unchanged, 0 removed, 1 reused by content'
	chmod -x script
	sync_inputs 'test ! -x script; cp script result' '0 sent, 1 unchanged, 0 removed, 1 reused by content'
	rm script
	printf altered > data
	sync_inputs 'cp data result' "$2 sent, 0 unchanged, 1 removed"
	printf initial > data
	sync_inputs 'cp data result' '0 sent, 0 unchanged, 0 removed, 1 reused by content'
	if grep -q 'Uploaded' "$tmp/log"; then exit 1; fi
)
content_inputs cold 1

# Explicit batches use the same protocol with and without a persistent worker.
multiple_outputs() (
	mkdir "$tmp/$1"
	cd "$tmp/$1"
	set -- --host example --verbose --output bin/tool --output 'lib/a b.a' --output config.h
	printf original > config.h
	"$distx" build "$@" sh -ec '
		test ! -e config.h
		mkdir -p bin lib
		printf first > bin/tool
		chmod +x bin/tool
		cp bin/tool "lib/a b.a"
		printf header > config.h
		cp bin/tool unrequested
	' </dev/null 2>"$tmp/log"
	test -x bin/tool
	test "$(cat config.h)" = header
	test ! -e unrequested
	cmp bin/tool 'lib/a b.a'
	grep -q 'Deduplicated lib/a b.a from bin/tool' "$tmp/log"
	"$distx" run "$@" sh -c 'printf second > config.h' </dev/null 2>"$tmp/log"
	grep -q '0 sent,' "$tmp/log"
	test "$(grep -c 'download skipped' "$tmp/log")" -eq 2
	test "$(cat config.h)" = second
	if "$distx" build "$@" --output missing sh -c 'echo late > bin/tool' </dev/null 2>"$tmp/log"; then
		exit 1
	fi
	grep -q 'missing or unsafe output: missing' "$tmp/log"
	test "$(cat bin/tool)" = first
	status=0
	"$distx" run "$@" sh -c 'echo bad > bin/tool; echo bad > config.h; exit 23' </dev/null 2>"$tmp/log" || status=$?
	test "$status" -eq 23
	test "$(cat bin/tool)" = first
	test "$(cat config.h)" = second
	"$distx" run "$@" sh -ec '
		test ! -e bin/tool
		test ! -e config.h
		cp "lib/a b.a" bin/tool
		printf restored > config.h
	' </dev/null 2>"$tmp/log"
	test "$(cat config.h)" = restored

	# A different command must not turn a returned file into a synced input.
	"$distx" run --host example --reuse-output .private/result sh -ec '
		mkdir -p .private
		printf hidden > .private/result
	' </dev/null
	"$distx" sync --dry-run . > "$tmp/preview"
	test ! -s "$tmp/preview"
	"$distx" sync --dry-run --print0 . > "$tmp/preview"
	test ! -s "$tmp/preview"
	"$distx" sync --dry-run --print0 --include config.h . > "$tmp/preview"
	printf 'config.h\0' > "$tmp/expected"
	cmp "$tmp/expected" "$tmp/preview"
	"$distx" run --host example --sync --verbose true </dev/null 2>"$tmp/log"
	grep -q '0 sent, 0 unchanged, 0 removed, 0 reused' "$tmp/log"
	"$distx" build "$@" sh -ec 'test "$(cat config.h)" = restored' </dev/null 2>"$tmp/log"
	printf local > config.h
	"$distx" run --host example --sync cat config.h </dev/null > "$tmp/result"
	test "$(cat "$tmp/result")" = restored
	"$distx" run --host example --include config.h cat config.h </dev/null > "$tmp/result"
	cmp config.h "$tmp/result"
)
multiple_outputs once

# One command may select different products from a config file or stdin.
product_inputs() (
	mkdir "$tmp/products-$1"
	cd "$tmp/products-$1"
	cat > generate <<'SH'
set -eu
read -r target || target=$(cat config)
if ! test -f "$target"; then
	printf '%s' "$target" > "$target"
	chmod +x "$target"
fi
SH
	build_product() {
		"$distx" build --host example sh generate 2>"$tmp/log"
	}
	printf first > config
	build_product </dev/null
	mv first "$tmp/saved"
	build_product </dev/null
	cmp first "$tmp/saved"
	mv first "$tmp/saved"
	printf second > config
	build_product </dev/null
	test ! -e first
	test -x second
	mv second "$tmp/saved"
	printf 'third\n' > "$tmp/stdin"
	build_product < "$tmp/stdin"
	test ! -e second
	test -x third
	mv third "$tmp/saved"
	printf 'fourth\n' > "$tmp/stdin"
	build_product < "$tmp/stdin"
	test ! -e third
	test -x fourth
	mv fourth "$tmp/saved"
	printf 'fifth\n' | build_product
	test ! -e fourth
	test -x fifth
)
product_inputs once

# Generic discovery uses execute bits even when a file resembles a known format.
generic_formats() (
	mkdir "$tmp/formats-$1"
	cd "$tmp/formats-$1"
	"$distx" build --host example sh -ec '
		printf "MZ" > notes
		printf "\000asmdata" > module
		printf "\317\372\355\376" > object
		printf "\177ELF\002\001\000\000\000\000\000\000\000\000\000\000\002\000" > library
		printf "\177ELF\002\001\000\000\000\000\000\000\000\000\000\000\001\000" > tool
		printf unknown > result.anything
		chmod +x tool result.anything
	' </dev/null 2>"$tmp/log"
	test -x tool
	test -x result.anything
	for path in notes module object library; do
		test ! -e "$path"
	done
	"$distx" build --host example --output module true </dev/null
	printf '\000asmdata' | cmp - module
)
generic_formats once
for option in --output --reuse-output; do
	if "$distx" run --host example "$option" a --reuse-output b true </dev/null 2>"$tmp/log"; then exit 1; fi
	grep -q 'Usage:' "$tmp/log"
done
if "$distx" run --host example --reuse-output a --output b true </dev/null 2>"$tmp/log"; then exit 1; fi
grep -q 'Usage:' "$tmp/log"
for path in ./a a/b ../outside; do
	if "$distx" build --host example --output a --output "$path" true </dev/null 2>"$tmp/log"; then exit 1; fi
	grep -Eq '(duplicate output|conflicting output|workspace-relative output)' "$tmp/log"
done

"$distx" connect example >/dev/null
trap '"$distx" disconnect example >/dev/null; rm -rf "$tmp"' EXIT
content_inputs warm 0
multiple_outputs connected
grep -q 'persistent workspace worker' "$tmp/log"
product_inputs connected
generic_formats connected
"$distx" build --generic --verbose --exclude omitted --host example cargo build </dev/null 2>"$tmp/log"
grep -q 'persistent workspace worker' "$tmp/log"
grep -q '0 sent,' "$tmp/log"
grep -q 'download skipped' "$tmp/log"
printf changed > target/input.rlib
"$distx" build --exclude omitted --host example cargo build </dev/null 2>"$tmp/log"
test "$(cat node_modules/result.pyc)" = changedsecond
"$distx" build --exclude omitted --host example --output report.jar cargo build </dev/null
test "$(cat report.jar)" = metadata
"$distx" run --host example --sync cat target/input.rlib </dev/null > "$tmp/result"
cmp target/input.rlib "$tmp/result"

# One payload for a hard link and a separate copy with different permissions.
# Equal length alone must never merge outputs.
mkdir "$tmp/duplicates"
cd "$tmp/duplicates"
printf first > input
cat > generate <<'SH'
set -eu
mkdir -p out
rm -f out/a out/b
(printf '\000asm'; cat input) > out/a
ln out/a out/b
cp out/a out/c
chmod +x out/a
chmod -x out/c
printf '\000asmother' > out/d
SH
duplicates() {
	"$distx" build --verbose --host example --output out/a --output out/b \
		--output out/c --output out/d sh generate </dev/null 2>"$tmp/log"
	cmp out/a out/b
	cmp out/a out/c
	test -x out/a
	test -x out/b
	test ! -x out/c
	printf '\000asmother' | cmp - out/d
	(printf '\000asm'; cat input) | cmp - out/a
}
duplicates
test "$(grep -c '0 bytes transferred for 9 bytes, 9 reused' "$tmp/log")" -eq 2
test "$(grep -c 'Retrieved .* ([1-9]' "$tmp/log")" -eq 2
python3 -B -c 'import os; assert len({os.stat("out/"+n).st_ino for n in "abc"}) == 3'
duplicates
test "$(grep -c 'download skipped' "$tmp/log")" -eq 4
rm out/a
duplicates
grep -q 'Deduplicated out/a from out/b' "$tmp/log"
grep -q 'Retrieved out/a (0 bytes transferred' "$tmp/log"
printf newer > input
duplicates
test "$(grep -c 'Deduplicated' "$tmp/log")" -eq 2
test "$(grep -c 'Retrieved .* ([1-9]' "$tmp/log")" -eq 1

# Editing an installed product must not upload it when switching commands.
printf personal > out/a
"$distx" sync --dry-run . > "$tmp/preview"
if grep -q '  out/a$' "$tmp/preview"; then exit 1; fi
"$distx" run --host example --sync cat out/a </dev/null > "$tmp/result"
(printf '\000asm'; cat input) | cmp - "$tmp/result"
"$distx" run --host example --include out/a cat out/a </dev/null > "$tmp/result"
cmp out/a "$tmp/result"

# Do not silently forget an input that the command turned into a directory.
mkdir "$tmp/types"
cd "$tmp/types"
printf value > source
"$distx" run --sync --host example sh -c 'mv source saved; mkdir source; touch source/generated' </dev/null
mv source "$tmp/original"
for attempt in 1 2; do
	if "$distx" run --sync --host example true </dev/null 2>"$tmp/log"; then exit 1; fi
	grep -q 'input changed type on worker: source' "$tmp/log"
done

# Generic arguments are opaque. These switches select different products.
mkdir "$tmp/history"
cd "$tmp/history"
cat > generator <<'SH'
#!/bin/sh
set -eu
case "$*" in
	-j1) output=first ;;
	-j2) output=second ;;
	'--jobs 3') output=third ;;
	--jobs=4) output=fourth ;;
	*) exit 1 ;;
esac
if ! test -e "$output"; then
	printf '%s' "$*" > "$output"
	chmod +x "$output"
fi
SH
chmod +x generator
check_product() {
	expected=$1
	shift
	"$distx" build --host example ./generator "$@" </dev/null 2>"$tmp/log"
	test "$(cat "$expected")" = "$*"
	mv "$expected" "$tmp/last-product"
	test "$(ls)" = generator
}
check_product first -j1
check_product second -j2
check_product third --jobs 3
check_product fourth --jobs=4
check_product first -j1

# Only the optional Make adapter shares history across job counts.
if [ "$1" = 1 ]; then
	mkdir "$tmp/jobs"
	cd "$tmp/jobs"
	printf 'tool:\n\tprintf ok > tool && chmod +x tool\nother:\n\t@true\n' > Makefile
	"$distx" build --adapters --host example make -j2 </dev/null 2>"$tmp/log"
	mv tool "$tmp/original-tool"
	"$distx" build --adapters --host example make -j4 other </dev/null 2>"$tmp/log"
	test ! -e tool
	"$distx" build --adapters --host example make -j4 </dev/null 2>"$tmp/log"
	cmp tool "$tmp/original-tool"
fi

# A signal must mean the same thing locally and through the worker.
mkdir "$tmp/signals"
cd "$tmp/signals"
for host in localhost example; do
	status=0
	"$distx" run --sync --host "$host" sh -c 'kill -TERM $$' </dev/null || status=$?
	test "$status" -eq 143
done
