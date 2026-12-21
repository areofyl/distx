#include <stdio.h>
#include <string.h>
#include <sys/wait.h>
#include <unistd.h>

static int run_command(char *args[]) {
	pid_t pid = fork();

	if (pid < 0) {
		perror("fork");
		return 1;
	}

	if (pid == 0) {
		execvp(args[0], args);
		perror("execvp");
		_exit(1);
	}

	int status;
	if (waitpid(pid, &status, 0) < 0) {
		perror("waitpid");
		return 1;
	}
	return WIFEXITED(status) ? WEXITSTATUS(status) : 1;
}

int main(int argc, char *argv[]) {
	if (argc == 2 && strcmp(argv[1], "--help") == 0) {
		puts("Usage: distx run [--host <host>] <command> [args...]\n"
			"\nCommands:\n"
			"  run        Execute a command\n"
			"\nOptions:\n"
			"  --host <host>  Print the selected host and exit\n"
			"  --help         Show help\n"
			"  --version      Show version");
		return 0;
	}

	if (argc == 2 && strcmp(argv[1], "--version") == 0) {
		puts("distx 0.0.1");
		return 0;
	}

	if (argc < 3 || strcmp(argv[1], "run") != 0) {
		fprintf(stderr, "Usage: %s run [--host <host>] <command> [args...]\n", argv[0]);
		return 1;
	}

	if (strcmp(argv[2], "--host") == 0) {
		if (argc < 5 || argv[3][0] == '\0' || argv[3][0] == '-') {
			fprintf(stderr, "Usage: %s run --host <host> <command> [args...]\n", argv[0]);
			return 1;
		}
		printf("Selected host: %s\n", argv[3]);
		return 0;
	}

	return run_command(&argv[2]);
}
