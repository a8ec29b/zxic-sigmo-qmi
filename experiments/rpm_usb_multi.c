/* Standalone experiment: pair exclusive RPM and USB gadget TTY devices.
 * It does not stop the vendor service or provide recovery supervision. */
#ifdef ZXIC_HOST_TEST
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <sys/ioctl.h>
#include <termios.h>
#include <unistd.h>
static long call(long n, long a, long b, long c) {
    long r;
    switch (n) {
    case 3: r = read(a, (void *)b, c); break;
    case 4: r = write(a, (const void *)b, c); break;
    case 5: r = open((const char *)a, b); break;
    case 6: r = close(a); break;
    case 54: r = ioctl(a, b, c); break;
    case 168: r = poll((struct pollfd *)a, b, c); break;
    default: return -1;
    }
    return r < 0 ? -errno : r;
}
#else
struct pollfd { int fd; short events, revents; };
struct termios { unsigned int c_iflag, c_oflag, c_cflag, c_lflag; unsigned char line, c_cc[19]; };
#define POLLIN 1
#define POLLOUT 4
#define POLLERR 8
#define POLLHUP 16
#define POLLNVAL 32
#define O_RDWR 2
#define O_NONBLOCK 04000
#define TCGETS 0x5401
#define TCSETS 0x5402
#define VTIME 5
#define VMIN 6
void *memset(void *ptr, int value, unsigned long size) {
    unsigned char *bytes = ptr;
    while (size--) *bytes++ = (unsigned char)value;
    return ptr;
}
static long call(long n, long a, long b, long c) {
    register long r0 __asm__("r0") = a, r1 __asm__("r1") = b, r2 __asm__("r2") = c, r7 __asm__("r7") = n;
    __asm__ volatile("svc 0" : "+r"(r0) : "r"(r1), "r"(r2), "r"(r7) : "memory");
    return r0;
}
#endif

#define PAIRS 4
#define BUFFER 4096
struct flow { unsigned char data[BUFFER]; int start, end; };
struct pair { int fd[2], saved; struct termios original; struct flow flow[2]; };

static void message(const char *text) {
    int n = 0;
    while (text[n]) n++;
    call(4, 2, (long)text, n);
}

#ifdef ZXIC_TRACE
static void trace(int pair, int side, char operation) {
    char line[] = "pair=0 side=0 op=R\n";
    line[5] += pair;
    line[12] += side;
    line[17] = operation;
    message(line);
}
#endif

static int flush(struct pair *pair, int index, int side) {
    struct flow *flow = &pair->flow[1 - side];
    long r;
    if (flow->start == flow->end) return 0;
#ifdef ZXIC_TRACE
    trace(index, side, 'W');
#else
    (void)index;
#endif
    r = call(4, pair->fd[side], (long)(flow->data + flow->start), flow->end - flow->start);
    if (r == -4 || r == -11) return 0;
    if (r <= 0) { message("write failed\n"); return -1; }
    flow->start += (int)r;
    return 0;
}

int run(int argc, char **argv) {
    struct pair pairs[PAIRS] = {0};
    struct pollfd fds[PAIRS * 2];
    int count, i, side, status = 1;
    if (argc < 3 || argc > 1 + PAIRS * 2 || !(argc & 1)) {
        message("usage: rpm-usb-multi RPM TTY [RPM TTY ...]\n");
        return 2;
    }
    count = (argc - 1) / 2;
    for (i = 0; i < count; i++) pairs[i].fd[0] = pairs[i].fd[1] = -1;
    for (i = 0; i < count; i++) {
        struct termios raw;
        for (side = 0; side < 2; side++) {
            pairs[i].fd[side] = (int)call(5, (long)argv[1 + i * 2 + side], O_RDWR | O_NONBLOCK, 0);
            if (pairs[i].fd[side] < 0) { message("open failed\n"); goto done; }
        }
        /* Vendor firmware issues these ioctls even when they return ENOTTY. */
        call(54, pairs[i].fd[0], 0x40045201, 0x2000);
        call(54, pairs[i].fd[0], 0x40045204, 0);
        call(54, pairs[i].fd[0], 0x40045207, 0);
        if (call(54, pairs[i].fd[1], TCGETS, (long)&pairs[i].original) < 0) {
            message("TCGETS failed\n"); goto done;
        }
        pairs[i].saved = 1;
        raw = pairs[i].original;
        raw.c_iflag = raw.c_oflag = raw.c_lflag = 0;
        raw.c_cflag |= 0x880;
        raw.c_cc[VTIME] = 0;
        raw.c_cc[VMIN] = 1;
        if (call(54, pairs[i].fd[1], TCSETS, (long)&raw) < 0) {
            message("TCSETS failed\n"); goto done;
        }
    }
    message("READY\n");
    for (;;) {
        long r;
        int retry_rpm = 0;
        for (i = 0; i < count; i++) for (side = 0; side < 2; side++) {
            struct flow *src = &pairs[i].flow[side], *dst = &pairs[i].flow[1 - side];
            struct pollfd *p = &fds[i * 2 + side];
            p->fd = pairs[i].fd[side];
            p->events = (src->start == src->end ? POLLIN : 0) |
                        (side && dst->start < dst->end ? POLLOUT : 0);
            if (!side && dst->start < dst->end) retry_rpm = 1;
            p->revents = 0;
        }
        r = call(168, (long)fds, count * 2, retry_rpm ? 25 : -1);
        if (r == -4) continue;
        if (r < 0) { message("poll failed\n"); goto done; }
        for (i = 0; i < count; i++) for (side = 0; side < 2; side++) {
            struct pollfd *p = &fds[i * 2 + side];
            struct flow *src = &pairs[i].flow[side];
            if (p->revents & (POLLERR | POLLHUP | POLLNVAL)) { message("port lost\n"); goto done; }
            if (p->revents & POLLIN) {
                r = call(3, p->fd, (long)src->data, BUFFER);
                if (r == -4 || r == -11) continue;
                if (r <= 0) { message("read failed\n"); goto done; }
#ifdef ZXIC_TRACE
                trace(i, side, 'R');
#endif
                src->start = 0; src->end = (int)r;
                if (flush(&pairs[i], i, 1 - side) < 0) goto done;
            }
            if ((!side || (p->revents & POLLOUT)) && flush(&pairs[i], i, side) < 0) goto done;
        }
    }
done:
    for (i = 0; i < count; i++) {
        if (pairs[i].saved) call(54, pairs[i].fd[1], TCSETS, (long)&pairs[i].original);
        for (side = 0; side < 2; side++) if (pairs[i].fd[side] >= 0) call(6, pairs[i].fd[side], 0, 0);
    }
    return status;
}
#ifdef ZXIC_HOST_TEST
int main(int argc, char **argv) { return run(argc, argv); }
#else
__asm__(".global _start\n_start:\n ldr r0, [sp]\n add r1, sp, #4\n bl run\n mov r7, #1\n svc #0\n");
#endif
