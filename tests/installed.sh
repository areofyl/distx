#!/bin/sh
# Exercise an installation with fresh client and worker homes outside the checkout.
set -eu
bindir=$(cd "$1" && pwd)
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
unset MAKEFLAGS MAKELEVEL MFLAGS DISTX_HOST DISTX_HOSTS DISTX_DOWNLOAD_KIB
export HOME="$tmp/client" WORKER="$tmp/worker" WORKER_PATH="$PATH"
mkdir "$HOME" "$WORKER" "$tmp/bin" "$tmp/project"
cp tests/test.c "$tmp/project/"
cat > "$tmp/bin/ssh" <<'EOF'
#!/bin/sh
set -eu
test "$1" = -T && test "$2" = -- && test "$3" = builder || exit 1
export HOME="$WORKER" PATH="$WORKER_PATH"
cd "$HOME"
exec sh -c "$4"
EOF
chmod 700 "$tmp/bin/ssh"
export PATH="$tmp/bin:$bindir:$PATH"
cd "$tmp/project"
test "$(command -v distx)" = "$bindir/distx"
distx --version
distx sync --dry-run . > "$tmp/preview"
test "$(wc -l < "$tmp/preview")" -eq 1
grep -Eq '^[0-9a-f]{64}  test\.c$' "$tmp/preview"
test ! -e "$WORKER/.distx"
distx build --host builder --output hello sh -ec 'cc test.c -o hello; ./hello' </dev/null > "$tmp/result"
test "$(cat "$tmp/result")" = 'Hello from distx!'
test "$(./hello)" = 'Hello from distx!'

cat > Makefile <<'EOF'
build/hello: test.c
	mkdir -p build
	$(CC) test.c -o build/hello
EOF
distx build --host builder --output build/hello make build/hello </dev/null
test "$(./build/hello)" = 'Hello from distx!'
