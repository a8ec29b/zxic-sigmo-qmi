#include "../device/ip_packet.h"

int main(void) {
    unsigned char ip4[4] = {192, 0, 2, 1};
    unsigned char packet4[23] = {0x45, 0, 0, 23, 0, 1, 0, 0, 64, 17, 0, 0,
                                 192, 0, 2, 1, 198, 51, 100, 2, 1, 2, 3};
    unsigned char ip6[16] = {0x20, 1, 0x0d, 0xb8};
    unsigned char packet6[40] = {0x60, 0, 0, 0, 0, 0, 17, 64,
                                 0x20, 1, 0x0d, 0xb8};
    if (!packet_matches(packet4, 23, ip4, 4, 1) || packet_matches(packet4, 23, ip4, 4, 0)) return 1;
    if (packet_matches(packet4, 22, ip4, 4, 1)) return 2;
    packet4[0] = 0x44;
    if (packet_matches(packet4, 23, ip4, 4, 1)) return 3;
    if (!packet_matches(packet6, 40, ip6, 16, 1) || packet_matches(packet6, 40, ip6, 16, 0)) return 4;
    return 0;
}
