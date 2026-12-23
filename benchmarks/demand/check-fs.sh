#!/bin/sh
# Exercise the same source operations on Linux and OpenBSD without a mount.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cd "$work"
mkdir project
cd project
mkdir nested
head -c 156789 /dev/urandom > 'nested/a file'
chmod 755 'nested/a file'
touch empty .env
i=0
while [ "$i" -lt 35 ]; do
	touch "nested/$i"
	i=$((i+1))
done
probe() {
	python3 -B "$here/filesystem.py" --host "$host" "$@" > ../result || return 1
	cat ../result
}
host=${1:-localhost}
probe --metadata-only 'nested/a file'
python3 -c 'import json
r = json.load(open("../result"))
assert r["size"] == 156789 and r["executable"] and r["siblings"] == 36
assert r["fetched"] == r["fetched_bytes"] == 0'
probe 'nested/a file'
python3 -c 'import json
r = json.load(open("../result"))
assert r["fetched"] == 1 and r["eligible"] == 37'
probe empty
python3 -c 'import json
assert json.load(open("../result"))["fetched"] == 0'
if probe .env 2>../error; then exit 1; fi
grep -q 'missing or excluded' ../error

# Pass --mount after the host to check a real, unprivileged kernel mount.
if [ "${2:-}" = --mount ]; then
	probe --mount --metadata-only 'nested/a file'
	python3 -c 'import json
assert json.load(open("../result"))["fetched"] == 0'
	probe --mount --expect-sha256 672eb8316fec83f94119a4193f9fc552513d56a147502f8be4830e017d817831 \
		checked --build sh -ec '
			test -x "$DISTX_SOURCE/nested/a file"
			test ! -e "$DISTX_SOURCE/.env"
			if touch "$DISTX_SOURCE/forbidden" 2>/dev/null; then exit 1; fi
			cat "$DISTX_SOURCE/nested/a file" > one
			cat "$DISTX_SOURCE/nested/a file" > two
			cmp one two
			printf "verified\n" > checked
		'
	python3 -c 'import json
assert json.load(open("../result"))["fetched"] == 1'
fi
