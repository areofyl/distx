#!/bin/sh
set -eu

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
root="$tmp/my project"
mkdir -p "$root/.git" "$root/build" "$root/src/target" "$root/src/empty"
touch "$root/.distx-slots-abc" "$root/.distx-rotation-abc"
touch "$root/.git/config" "$root/build/generated.c" "$root/src/target/cache"
touch "$root/.gitignore" "$root/src/file name.rs" "$root/src/test.o" "$root/test.c"
printf '#!/bin/sh\n' > "$root/configure"
chmod +x "$root/configure"
cp ./distx "$root/program"
ln -s .. "$root/src/loop"
mkfifo "$root/pipe"

printf '%s\n' .gitignore configure 'src/file name.rs' test.c > "$tmp/expected"
for directory in "$root" "$root/"; do
	./distx sync --dry-run "$directory" > "$tmp/actual"
	diff -u "$tmp/expected" "$tmp/actual"
done

for invalid in "$root/missing" "$root/test.c"; do
	if ./distx sync --dry-run "$invalid" 2>/dev/null; then
		echo "Unexpected success for $invalid" >&2
		exit 1
	fi
done
