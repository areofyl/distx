#!/bin/sh
set -eu
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
cat > "$tmp/ssh" <<'EOF'
#!/bin/sh
test "$1" = -- || exit 1
printf '%s %s\n' "$2" "$3"
EOF
printf '#!/bin/sh\necho local\n' > "$tmp/cc"
chmod +x "$tmp/ssh" "$tmp/cc"
export PATH="$tmp:$PATH" XDG_RUNTIME_DIR="$tmp" DISTX_HOSTS=pool DISTX_HOST=default
test "$(./distx run --host foo cc -dumpmachine)" = "foo 'cc' '-dumpmachine'"
test "$(./distx run cc -dumpmachine)" = "default 'cc' '-dumpmachine'"
test "$(./distx run --host localhost cc -dumpmachine)" = local
test "$(./distx run --host foo cc hello.o -o hello)" = "foo 'cc' 'hello.o' '-o' 'hello'"
unset DISTX_HOST
test "$(./distx run cc hello.o -o hello)" = "pool 'cc' 'hello.o' '-o' 'hello'"
test "$(./distx run --adapters cc hello.o -o hello)" = local
test "$(./distx run --adapters cc -dumpmachine)" = local
test "$(./distx exec localhost cc -dumpmachine)" = local
test "$(./distx run --host foo make)" = "foo 'make'"
test "$(./distx run --host foo cargo build)" = "foo 'cargo' 'build'"
test "$(./distx run --host foo cc -c missing.c -o out.o)" = "foo 'cc' '-c' 'missing.c' '-o' 'out.o'"
test "$(./distx run --generic --host foo make)" = "foo 'make'"
test "$(./distx run --generic --host foo cc -c missing.c -o out.o)" = "foo 'cc' '-c' 'missing.c' '-o' 'out.o'"
test "$(./distx run --adapters --host foo --no-sync cc -c missing.c -o out.o)" = "foo 'cc' '-c' 'missing.c' '-o' 'out.o'"

# A supported invocation still takes the file-transfer path through the adapter.
cat > "$tmp/ssh" <<'EOF'
#!/bin/sh
test "$1" = -T && test "$2" = -- && test "$3" = foo || exit 1
cat
EOF
printf source > "$tmp/input.c"
unset DISTX_REMOTE_CC DISTX_COMPRESS
./distx run --adapters --host foo cc -c "$tmp/input.c" -o "$tmp/result.o"
cmp "$tmp/input.c" "$tmp/result.o"

# An outer local build can launch distx again. Do not block on its own slot.
python3 - <<'PY'
import os, subprocess
for slots in (1, 2):
	env = dict(os.environ, DISTX_HOSTS=f'localhost/{slots}')
	result = subprocess.run(['./distx', 'run', './distx', 'run', 'true'],
		env=env, timeout=3, capture_output=True)
	if slots == 1:
		assert result.returncode and b'nested job' in result.stderr, result
	else:
		assert result.returncode == 0, result
PY
