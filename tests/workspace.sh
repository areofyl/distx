#!/bin/sh
set -eu
unset MAKEFLAGS MAKELEVEL MFLAGS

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
exec sh -c "$3"
EOF
chmod +x "$tmp/bin/ssh"
remote() {
	"$distx" run --verbose --host test-host "$@" 2>"$tmp/log" </dev/null
}

cd "$tmp/project"
git init -q
printf 'ignored\n' > .gitignore
touch ignored .env
printf 'all:\n\t@cat "data file"\n\t@echo keep > output\n' > Makefile
printf first > 'data file'
remote pwd > "$tmp/result"
test "$(cat "$tmp/result")" = "$WORKER"
test ! -e "$WORKER/.distx"
"$distx" sync --dry-run . > "$tmp/preview"
test "$(wc -l < "$tmp/preview")" -eq 3
test ! -e "$WORKER/.distx"

remote make > "$tmp/result"
test "$(cat "$tmp/result")" = first
grep -q '3 sent, 0 unchanged' "$tmp/log"
remote make > "$tmp/result"
grep -q '0 sent, 3 unchanged' "$tmp/log"
printf other > 'data file'
remote make > "$tmp/result"
test "$(cat "$tmp/result")" = other
grep -q '1 sent, 2 unchanged' "$tmp/log"
remote --sync sh -c 'test ! -e ignored && test ! -e .env && echo changed > "data file"'
remote --sync cat 'data file' > "$tmp/result"
test "$(cat "$tmp/result")" = other
grep -q '1 sent, 2 unchanged' "$tmp/log"

mv 'data file' renamed
remote --sync sh -c 'test ! -e "data file" && test -e output && test -e renamed'
grep -q '1 sent, 2 unchanged, 1 removed' "$tmp/log"
printf '#!/bin/sh\ncat\nexit 23\n' > script
chmod +x script
status=0
"$distx" run --host test-host --sync ./script < "$distx" > "$tmp/result" || status=$?
test "$status" -eq 23
cmp "$distx" "$tmp/result"
printf 'all:\n\t@echo plain\n' > "$WORKER/Makefile"
remote --no-sync make > "$tmp/result"
test "$(cat "$tmp/result")" = plain
if grep -q 'Sync:' "$tmp/log"; then exit 1; fi

# Failed transfers must not launch a command or follow remote directory symlinks.
remote --sync sh -c 'ln -s "$HOME" unsafe'
mkdir unsafe
touch unsafe/outside
if remote --sync sh -c 'touch "$HOME/ran"'; then exit 1; fi
test ! -e "$WORKER/outside"
test ! -e "$WORKER/ran"
