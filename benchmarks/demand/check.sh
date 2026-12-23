#!/bin/sh
# Run after make. The optional host must have cc, Python 3 and GNU Make.
set -eu
run=$(cd "$(dirname "$0")" && pwd)/run.py
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
host=${1:-localhost}
make=${MAKE:-make}
mkdir -p "$tmp/project/sub"
cd "$tmp/project"
printf 'result: main.c sub/message.h\n\tcc -I. -E -P main.c -o result\n' > Makefile
printf '#include "sub/message.h"\nMESSAGE\n' > main.c
echo '#define MESSAGE 42' > sub/message.h
echo unused > unused
echo excluded > .env
printf 'Makefile\nmain.c\n' > "$tmp/seed"

probe() {
	python3 -B "$run" --host "$host" --result result "$@" > "$tmp/log"
	cat "$tmp/log"
	python3 -c 'import json, sys
r = json.load(sys.stdin)
assert r["eligible"] == 4 and r["status"] == 0
assert r["sha256"] == "084c799cd551dd1d8d5c5f9a5d593b2e931f5e36122ee5c793c1d08a19839cc0"' < "$tmp/log"
}

probe -- "$make" -f Makefile result
grep -q '"fetched": 3,' "$tmp/log"
probe --seed "$tmp/seed" -- "$make" -f Makefile result
grep -q '"fetched": 1,' "$tmp/log"
if python3 -B "$run" --host "$host" -- cc -x c -E .env; then
	echo 'excluded file was readable' >&2
	exit 1
fi
probe --directories -- "$make" result
grep -q '"fetched": 4,' "$tmp/log"
