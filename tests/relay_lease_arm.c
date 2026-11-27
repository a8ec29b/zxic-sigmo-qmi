/* Run with qemu-arm or on ARM Linux, using the same freestanding syscall code. */
#define _start relay_program_start
#include "../device/ipv6_relay_arm.c"
#undef _start

__attribute__((noreturn)) void _start(void) {
    unsigned long start = monotonic_seconds();
    if (lease_expired(114, 100) || !lease_expired(115, 100) ||
        lease_expired(3, ~0UL - 5) || !lease_expired(10, ~0UL - 5)) finish(1);
    if (call(168, 0, 0, 1100, 0, 0, 0) < 0) finish(2);
    unsigned long end = monotonic_seconds();
    finish(end >= start + 1 && end <= start + 5 ? 0 : 3);
}
