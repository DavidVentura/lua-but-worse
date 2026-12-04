#include <signal.h>
#include <unistd.h>

// runtime errors abort, and the core dump the system writes for each one took a second per erroring test program
static void exit_on_abort(int signal) { _exit(128 + signal); }

__attribute__((constructor)) static void install(void) { signal(SIGABRT, exit_on_abort); }
