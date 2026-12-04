#include <signal.h>
#include <unistd.h>

// runtime errors abort, and crashes fault, and the core dump the system writes for each took a second per test program
static void exit_on_crash(int signal) { _exit(128 + signal); }

__attribute__((constructor)) static void install(void) {
    signal(SIGABRT, exit_on_crash);
#ifndef __SANITIZE_ADDRESS__
    // AddressSanitizer reports faults from its own handler, which this would replace
    signal(SIGSEGV, exit_on_crash);
    signal(SIGBUS, exit_on_crash);
    signal(SIGFPE, exit_on_crash);
    signal(SIGILL, exit_on_crash);
#endif
}
