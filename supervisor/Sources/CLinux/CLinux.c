#define _GNU_SOURCE
#include "CLinux.h"
#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <spawn.h>
#include <sys/prctl.h>
#include <unistd.h>

extern char **environ;

int gen5w_spawn_worker(char *const argv[], int lease, int disk_lease, int log, pid_t *pid)
{
    posix_spawn_file_actions_t actions;
    posix_spawnattr_t attributes;
    int error = posix_spawn_file_actions_init(&actions);
    if (error) return error;
    error = posix_spawnattr_init(&attributes);
    if (error) {
        posix_spawn_file_actions_destroy(&actions);
        return error;
    }
    // Move the disk lease away from the worker's reserved descriptors before
    // dup2 changes their meanings in the child.
    int disk_source = fcntl(disk_lease, F_DUPFD_CLOEXEC, 5);
    if (disk_source < 0) {
        error = errno;
        posix_spawnattr_destroy(&attributes);
        posix_spawn_file_actions_destroy(&actions);
        return error;
    }
    if (!(error = posix_spawnattr_setflags(&attributes, POSIX_SPAWN_SETSID)) &&
        !(error = posix_spawn_file_actions_addopen(&actions, STDIN_FILENO, "/dev/null", O_RDONLY, 0)) &&
        !(error = posix_spawn_file_actions_adddup2(&actions, log, STDOUT_FILENO)) &&
        !(error = posix_spawn_file_actions_adddup2(&actions, log, STDERR_FILENO)) &&
        !(error = posix_spawn_file_actions_adddup2(&actions, lease, 3)) &&
        !(error = posix_spawn_file_actions_adddup2(&actions, disk_source, 4)) &&
        !(error = posix_spawn_file_actions_addclosefrom_np(&actions, 5))) {
        error = posix_spawn(pid, argv[0], &actions, &attributes, argv, environ);
    }
    close(disk_source);
    posix_spawnattr_destroy(&attributes);
    posix_spawn_file_actions_destroy(&actions);
    return error;
}

int gen5w_exec_child(char *const argv[], pid_t parent)
{
    if (prctl(PR_SET_PDEATHSIG, SIGKILL) < 0) return errno;
    if (getppid() != parent) return ESRCH;
    execv(argv[0], argv);
    return errno;
}

static volatile sig_atomic_t shutdown_requested;

static void handle_shutdown(int signal_number)
{
    (void)signal_number;
    shutdown_requested = 1;
}

int gen5w_watch_shutdown(void)
{
    struct sigaction action = { .sa_handler = handle_shutdown };
    sigemptyset(&action.sa_mask);
    return sigaction(SIGTERM, &action, 0) || sigaction(SIGINT, &action, 0);
}

int gen5w_should_shutdown(void)
{
    return shutdown_requested;
}
