/* IP packet relay for the ZXIC device's ARM Linux userspace. */
#include "relay_lease.h"
#include "ip_packet.h"
struct sockaddr_in { unsigned short family; unsigned char port[2], ip[4], zero[8]; };
struct sockaddr_ll { unsigned short family, protocol; int ifindex; unsigned short hatype; unsigned char pkttype, halen, addr[8]; };
struct ifreq { char name[16]; int index; char rest[20]; };
struct pollfd { int fd; short events, revents; };
struct timespec { long seconds, nanoseconds; };

void *memset(void *dst, int value, unsigned int n) {
    unsigned char *p = dst; while (n--) *p++ = (unsigned char)value; return dst;
}
static long call(long nr, long a, long b, long c, long d, long e, long f) {
    register long r0 __asm__("r0") = a, r1 __asm__("r1") = b, r2 __asm__("r2") = c;
    register long r3 __asm__("r3") = d, r4 __asm__("r4") = e, r5 __asm__("r5") = f, r7 __asm__("r7") = nr;
    __asm__ volatile("svc 0" : "+r"(r0) : "r"(r1), "r"(r2), "r"(r3), "r"(r4), "r"(r5), "r"(r7) : "memory");
    return r0;
}
__attribute__((noreturn)) static void finish(int code) { call(1, code, 0, 0, 0, 0, 0); __builtin_unreachable(); }
static void report_send_error(long result, long expected) {
    char message[] = "packet send result=            expected=            \n";
    unsigned long values[2] = {(unsigned long)(result < 0 ? -result : result), (unsigned long)expected};
    int offsets[2] = {19, 39};
    for (int i = 0; i < 2; i++) {
        int pos = offsets[i] + 10;
        do { message[pos--] = '0' + values[i] % 10; values[i] /= 10; } while (values[i]);
        if (i == 0 && result < 0) message[pos] = '-';
    }
    call(4, 2, (long)message, sizeof(message) - 1, 0, 0, 0);
}
static unsigned long monotonic_seconds(void) {
    struct timespec now;
    if (call(263, 1, (long)&now, 0, 0, 0, 0) < 0) finish(8);
    return (unsigned long)now.seconds;
}
static int equal(const unsigned char *a, const unsigned char *b, int len) {
    for (int i = 0; i < len; i++) if (a[i] != b[i]) return 0;
    return 1;
}
static int decimal(const char **text, int limit) {
    const char *s = *text; int n = 0, digits = 0;
    while (*s >= '0' && *s <= '9') {
        n = n * 10 + *s++ - '0';
        if (n > limit) return -1;
        digits++;
    }
    *text = s; return digits ? n : -1;
}
static int ipv4(const char *s, unsigned char *out) {
    for (int i = 0; i < 4; i++) {
        int n = decimal(&s, 255);
        if (n < 0 || (i < 3 ? *s++ != '.' : *s != 0)) return 0;
        out[i] = n;
    }
    return 1;
}
static int hex(char c) {
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    if (c >= 'A' && c <= 'F') return c - 'A' + 10;
    return -1;
}
static int source_ip(const char *s, unsigned char *out) {
    int i = 0;
    while (*s && i < 16) {
        if (!s[1]) return 0;
        int a = hex(s[0]), b = hex(s[1]);
        if (a < 0 || b < 0) return 0;
        out[i++] = (a << 4) | b; s += 2;
    }
    return !*s && (i == 4 || i == 16) ? i : 0;
}

__attribute__((used, noreturn)) static void run(unsigned long *stack) {
    char **argv = (char **)(stack + 1); const char *port_text;
    struct ifreq req = {{0}, 0, {0}};
    struct sockaddr_in local = {2, {0}, {0}, {0}}, peer, last_peer;
    struct sockaddr_ll link = {17, 0, 0, 0, 0, 0, {0}}, incoming;
    struct pollfd fds[2]; unsigned char buf[1500], ims_ip[16], peer_ip[4]; unsigned int size;
    int ready = 0, port, address_size; unsigned long last_contact = 0;
    if (*stack != 6) finish(10);
    for (int i = 0; argv[1][i]; i++) {
        if (i >= 15) finish(10);
        req.name[i] = argv[1][i];
    }
    port_text = argv[3]; port = decimal(&port_text, 65535);
    address_size = source_ip(argv[5], ims_ip);
    if (!req.name[0] || !ipv4(argv[2], local.ip) || port <= 0 || *port_text ||
        !ipv4(argv[4], peer_ip) || !address_size) finish(10);
    link.protocol = address_size == 4 ? 0x0008 : 0xdd86;
    local.port[0] = port >> 8; local.port[1] = port;
    long udp = call(281, 2, 2, 0, 0, 0, 0), packet = call(281, 17, 2, link.protocol, 0, 0, 0);
    if (udp < 0) finish(11);
    if (packet < 0) finish(12);
    if (call(54, packet, 0x8933, (long)&req, 0, 0, 0) < 0) finish(2);
    link.ifindex = req.index;
    if (call(282, packet, (long)&link, sizeof(link), 0, 0, 0) < 0 ||
        call(282, udp, (long)&local, sizeof(local), 0, 0, 0) < 0) finish(3);
    fds[0] = (struct pollfd){udp, 1, 0}; fds[1] = (struct pollfd){packet, 1, 0};
    last_contact = monotonic_seconds();
    for (;;) {
        if (call(168, (long)fds, 2, 1000, 0, 0, 0) < 0) finish(4);
        if (lease_expired(monotonic_seconds(), last_contact)) finish(0);
        if (fds[0].revents & 1) {
            size = sizeof(peer); long n = call(292, udp, (long)buf, sizeof(buf), 0, (long)&peer, (long)&size);
            if (n < 0) finish(5);
            if (!equal(peer.ip, peer_ip, 4)) continue;
            if (n == 5 + address_size && equal(buf, (const unsigned char *)"ZXIC1", 5) && equal(buf + 5, ims_ip, address_size)) {
                last_peer = peer; last_contact = monotonic_seconds(); ready = 1;
                if (call(290, udp, (long)buf, n, 0, (long)&peer, sizeof(peer)) != n) finish(5);
                continue;
            }
            if (ready && n == 5 + address_size && equal(buf, (const unsigned char *)"ZXIC0", 5) &&
                equal(buf + 5, ims_ip, address_size) && equal(peer.port, last_peer.port, 2)) finish(0);
            if (!ready || !equal(peer.port, last_peer.port, 2) ||
                !packet_matches(buf, n, ims_ip, address_size, 1)) continue;
            long sent = call(290, packet, (long)buf, n, 0, (long)&link, sizeof(link));
            if (sent != n) {
                report_send_error(sent, n);
                finish(6);
            }
        }
        if (fds[1].revents & 1) {
            size = sizeof(incoming); long n = call(292, packet, (long)buf, sizeof(buf), 0, (long)&incoming, (long)&size);
            if (n < 0) finish(7);
            if (!ready || incoming.pkttype == 4 || !packet_matches(buf, n, ims_ip, address_size, 0)) continue;
            if (call(290, udp, (long)buf, n, 0, (long)&last_peer, sizeof(last_peer)) != n) finish(7);
        }
    }
}
__attribute__((naked, noreturn)) void _start(void) {
    __asm__ volatile("mov r0, sp\n b run");
}
