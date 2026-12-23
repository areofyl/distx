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
if [ "$1" = 0 ]; then
	"$distx" --help | grep -q 'Generic-only build'
	if LC_ALL=C grep -aEq 'DISTX_REMOTE_(CC|CARGO)|json-render-diagnostics|node_modules' "$distx"; then
		echo "Unexpected bundled tool adapter" >&2
		exit 1
	fi
	set --
else
	set -- --generic
fi

"$distx" sync --dry-run "$@" --exclude omitted . > "$tmp/preview"
test "$(wc -l < "$tmp/preview")" -eq 2
grep -q '  build/input.class$' "$tmp/preview"
grep -q '  target/input.rlib$' "$tmp/preview"
"$distx" build "$@" --exclude omitted --host example cargo build </dev/null 2>"$tmp/log"
test -x node_modules/result.pyc
test "$(cat node_modules/result.pyc)" = firstsecond
test ! -e report.jar

"$distx" connect example >/dev/null
trap '"$distx" disconnect example >/dev/null; rm -rf "$tmp"' EXIT
"$distx" build "$@" --verbose --exclude omitted --host example cargo build </dev/null 2>"$tmp/log"
grep -q 'persistent workspace worker' "$tmp/log"
grep -q '0 sent,' "$tmp/log"
grep -q 'download skipped' "$tmp/log"
printf changed > target/input.rlib
"$distx" build "$@" --exclude omitted --host example cargo build </dev/null 2>"$tmp/log"
test "$(cat node_modules/result.pyc)" = changedsecond
"$distx" build "$@" --exclude omitted --host example --output report.jar cargo build </dev/null
test "$(cat report.jar)" = metadata
"$distx" run "$@" --host example --sync cat target/input.rlib </dev/null > "$tmp/result"
cmp target/input.rlib "$tmp/result"
