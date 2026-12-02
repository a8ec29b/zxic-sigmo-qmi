/* Simulate an RPM descriptor that neither reports POLLOUT nor always writes all bytes. */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <poll.h>
#include <stddef.h>
#include <sys/types.h>

int poll(struct pollfd *fds, nfds_t count, int timeout) {
    static int (*real_poll)(struct pollfd *, nfds_t, int);
    if (!real_poll) real_poll = dlsym(RTLD_NEXT, "poll");
    for (nfds_t i = 0; i < count; i++)
        if (fds[i].fd == 3) fds[i].events &= ~POLLOUT;
    return real_poll(fds, count, timeout);
}

ssize_t write(int fd, const void *data, size_t size) {
    static ssize_t (*real_write)(int, const void *, size_t);
    static int rejected;
    if (!real_write) real_write = dlsym(RTLD_NEXT, "write");
    if (fd == 3 && !rejected++) {
        errno = EAGAIN;
        return -1;
    }
    if (fd == 3 && size > 3) size = 3;
    return real_write(fd, data, size);
}
