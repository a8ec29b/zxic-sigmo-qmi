/* Send router solicitations and print candidate Ethernet router advertisements. */
struct sockaddr6 { unsigned short family, port; unsigned int flow; unsigned char addr[16]; unsigned int scope; };
struct sockaddr_ll { unsigned short family, protocol; int ifindex; unsigned short hatype; unsigned char pkttype, halen, addr[8]; };
struct pollfd { int fd; short events, revents; };
struct ifreq { char name[16]; int index; char rest[20]; };
struct timespec { long seconds, nanoseconds; };

static long call(long n, long a, long b, long c, long d, long e, long f) {
    register long r0 __asm__("r0") = a, r1 __asm__("r1") = b, r2 __asm__("r2") = c;
    register long r3 __asm__("r3") = d, r4 __asm__("r4") = e, r5 __asm__("r5") = f, r7 __asm__("r7") = n;
    __asm__ volatile("svc 0" : "+r"(r0) : "r"(r1), "r"(r2), "r"(r3), "r"(r4), "r"(r5), "r"(r7) : "memory");
    return r0;
}
static int hex(char c) {
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    return -1;
}
static long now_seconds(void) {
    struct timespec t;
    if (call(263, 1, (long)&t, 0, 0, 0, 0) < 0) return -1;
    return t.seconds;
}
static int run(unsigned long *stack) {
    char **argv = (char **)(stack + 1);
    struct ifreq ifr = {{0}, 0, {0}};
    struct sockaddr6 src = {10, 0, 0, {0}, 0};
    struct sockaddr6 dst = {10, 0, 0, {0xff, 2, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 2}, 0};
    struct sockaddr_ll ll = {17, 768, 0, 0, 0, 0, {0}};
    struct pollfd p;
    unsigned char rs[8] = {133, 0, 0, 0, 0, 0, 0, 0}, buf[2048];
    char output[4097];
    const char *digits = "0123456789abcdef";
    int i, hops = 255, sent = 0;
    long s, packet, start, now, n;
    if (*stack != 3) return 10;
    for (i = 0; argv[1][i] && i < 15; i++) ifr.name[i] = argv[1][i];
    if (!i || argv[1][i]) return 10;
    for (i = 0; i < 16; i++) {
        if (!argv[2][2*i] || !argv[2][2*i+1]) return 10;
        int a = hex(argv[2][2*i]), b = hex(argv[2][2*i+1]);
        if (a < 0 || b < 0) return 10;
        src.addr[i] = (a << 4) | b;
    }
    if (argv[2][32]) return 10;
    s = call(281, 10, 3, 58, 0, 0, 0);
    packet = call(281, 17, 3, 768, 0, 0, 0);
    if (s < 0 || packet < 0 || call(54, s, 0x8933, (long)&ifr, 0, 0, 0) < 0) return 11;
    for (i = 0; ifr.name[i]; i++);
    if (call(294, s, 1, 25, (long)ifr.name, i + 1, 0) < 0) return 12;
    if (call(294, s, 41, 18, (long)&hops, sizeof(hops), 0) < 0) return 13;
    src.scope = dst.scope = ll.ifindex = ifr.index;
    if (call(282, s, (long)&src, sizeof(src), 0, 0, 0) < 0 ||
        call(282, packet, (long)&ll, sizeof(ll), 0, 0, 0) < 0) return 14;
    p = (struct pollfd){packet, 1, 0};
    start = now_seconds();
    if (start < 0) return 15;
    while ((now = now_seconds()) >= start && now - start < 8) {
        if (sent < 3 && now - start >= sent * 2) {
            if (call(290, s, (long)rs, sizeof(rs), 0, (long)&dst, sizeof(dst)) < 0) return 16;
            sent++;
        }
        if (call(168, (long)&p, 1, 200, 0, 0, 0) <= 0) continue;
        n = call(292, packet, (long)buf, sizeof(buf), 0, 0, 0);
        if (n < 70 || buf[12] != 0x86 || buf[13] != 0xdd || buf[20] != 58 || buf[54] != 134) continue;
        for (i = 0; i < n; i++) { output[2*i] = digits[buf[i] >> 4]; output[2*i+1] = digits[buf[i] & 15]; }
        output[n*2] = '\n';
        if (call(4, 1, (long)output, n*2+1, 0, 0, 0) != n*2+1) return 17;
    }
    return now < start ? 15 : 0;
}
__attribute__((used, noreturn)) static void entry(unsigned long *stack) {
    call(1, run(stack), 0, 0, 0, 0, 0);
    __builtin_unreachable();
}
__asm__(".global _start\n_start:\n mov r0, sp\n bl entry\n");
void *memset(void *p, int v, unsigned int n) { unsigned char *q = p; while (n--) *q++ = v; return p; }
