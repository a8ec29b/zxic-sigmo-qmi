/* Match a complete IP packet to the address owned by the relay. */
static int packet_matches(const unsigned char *p, long n, const unsigned char *ip,
                          int address_size, int outgoing) {
    int offset;
    if (n > 1400) return 0;
    if (address_size == 4) {
        if (n < 20 || p[0] >> 4 != 4 || (p[0] & 15) < 5 ||
            (p[0] & 15) * 4 > n || n != ((int)p[2] << 8) + p[3]) return 0;
        offset = outgoing ? 12 : 16;
    } else {
        if (n < 40 || p[0] >> 4 != 6 || n != 40 + ((int)p[4] << 8) + p[5]) return 0;
        offset = outgoing ? 8 : 24;
    }
    for (int i = 0; i < address_size; i++) if (p[offset + i] != ip[i]) return 0;
    return 1;
}
