#include <stdio.h>
#include <string.h>
#include <sys/wait.h>
#include <unistd.h>

int main(int argc, char *argv[]) {
	if (argc < 3 || strcmp(argv[1], "run") != 0) {
		fprintf(stderr, "Usage: %s run <command> [args...]\n", argv[0]);
		return 1;
	}

	pid_t pid = fork();

	if (pid < 0) {
		perror("fork");
		return 1;
	}

	if (pid == 0) {
		execvp(argv[2], &argv[2]);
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
