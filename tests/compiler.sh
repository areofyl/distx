#!/bin/sh
set -eu
distx=$PWD/distx
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
cd "$tmp"
mkdir aliases drivers
unset DISTX_REMOTE_CC DISTX_COMPRESS DISTX_HOST
export HOME="$tmp" XDG_RUNTIME_DIR="$tmp" DISTX_HOSTS=worker/2
export ORIGINAL_PATH="$PATH" PATH="$tmp/aliases:$tmp/aliases:$tmp/drivers:$PATH"
cat > drivers/ssh <<'EOF'
#!/bin/sh
set -eu
test "$1" = -T && test "$2" = -- && test "$3" = worker || exit 1
export PATH="$HOME/drivers:$ORIGINAL_PATH" WORKER=1
if test -e "$HOME/concurrent"; then
	mv "$HOME/concurrent" "$HOME/race.o"
fi
exec sh -c "$4"
EOF
cat > drivers/driver <<'EOF'
#!/bin/sh
set -eu
echo "${WORKER:-0} ${0##*/} $*" >> "$HOME/log"
case "${1:-}" in
	--version) echo "${0##*/}"; exit 0 ;;
	-fail) exit 31 ;;
esac
export PATH="$ORIGINAL_PATH"
exec cc "$@"
EOF
chmod +x drivers/ssh drivers/driver
target=aarch64-unknown-linux-gnu
for name in cc gcc clang gcc-16 "$target-cc" "$target-gcc" "$target-gcc-16" "$target-clang-22" "$target-g++"; do
	ln -s "$distx" "aliases/$name"
	ln -s driver "drivers/$name"
	test "$("$name" --version)" = "$name"
done

echo '#define RESULT 42' > local.h
printf '#include "local.h"\nint main(void) { return RESULT != 42; }\n' > 'with space.c'
driver=$target-gcc-16
: > log
"$driver" -c 'with space.c' -o 'with space.o'
grep -q "^0 $driver -E " log
grep -q "^1 $driver -c source.i " log

# Explicit prefixes preserve the local compiler path and allow a different
# compiler on the worker. The regular adapter also understands these names.
export DISTX_REMOTE_CC="$target-cc"
"$distx" compiler "$tmp/drivers/$target-clang-22" -c 'with space.c' -o explicit.o
grep -q "^0 $target-clang-22 -E " log
grep -q "^1 $target-cc -c source.i " log
"$distx" run --adapters "$tmp/drivers/$driver" -c 'with space.c' -o adapter.o
test -s adapter.o
test -s explicit.o

# Neither an existing output nor a newly created one may be silently replaced
# when another job publishes to the same path during the remote compile.
for version in first second; do
	echo "$version" > concurrent
	if "$distx" compiler "$driver" -c 'with space.c' -o race.o 2>err; then exit 1; fi
	test "$(cat race.o)" = "$version"
	grep -q 'output changed during compilation' err
done
"$distx" compiler "$driver" -c 'with space.c' -o race.o
"$tmp/aliases/$driver" race.o -o race
./race

# Local-only invocations must stay local even under a forced remote host.
export DISTX_HOST=worker
: > log
"$tmp/aliases/$driver" 'with space.o' -o check
./check
"$distx" compiler "$driver" -MMD -MF deps.d -c 'with space.c' -o dep.o
grep -q local.h deps.d
"$driver" -Wp,-MMD,forwarded.d -c 'with space.c' -o forwarded.o
grep -q local.h forwarded.d
"$target-g++" --version >/dev/null
"$driver" -dumpmachine >/dev/null
if "$driver" -fail; then exit 1; else test "$?" = 31; fi
test "$(wc -l < log)" -eq 6
if grep -q '^1 ' log; then exit 1; fi

# A missing driver must fail before launching another wrapper.
if PATH="$tmp/aliases" "$driver" --version 2>err; then exit 1; else test "$?" = 127; fi
grep -q 'cannot find real compiler' err
if "$distx" compiler not-a-driver 2>err; then exit 1; fi
grep -q 'Usage:' err
