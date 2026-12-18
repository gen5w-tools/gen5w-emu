#include <sys/types.h>

int gen5w_spawn_worker(char *const argv[], int lease, int disk_lease, int log, pid_t *pid);
int gen5w_exec_child(char *const argv[], pid_t parent);
int gen5w_watch_shutdown(void);
int gen5w_should_shutdown(void);
