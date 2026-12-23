#!/bin/sh
set -eu
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
mkdir -p "$tmp/home/.local/bin" "$tmp/bin"
cp build/distx-worker "$tmp/home/.local/bin"
export HOME="$tmp/home"
cat > "$tmp/bin/ssh" <<'EOF'
#!/bin/sh
set -eu
test "$1" = -T && test "$2" = -- && test "$3" = native || exit 1
PATH=/usr/bin:/bin
exec /bin/sh -c "$4"
EOF
chmod +x "$tmp/bin/ssh"
export PATH="$tmp/bin:$PATH"
./distx ping native | grep -q PONG
./distx connect native
trap './distx disconnect native >/dev/null; rm -rf "$tmp"' EXIT
test "$(printf input | ./distx exec native cat)" = input
test "$(./distx exec native printf %s 'two words' </dev/null)" = 'two words'
