/* Read PDP activity through the firmware's private AT request queue. */
extern void *dlopen(const char *, int);
extern void *dlsym(void *, const char *);
extern int msgget(int, int);
extern int msgctl(int, int, void *);
extern int msgrcv(int, void *, unsigned int, long, int);
extern int usleep(unsigned int);
extern int write(int, const void *, unsigned int);

int probe(void)
{
    static const char command[] = "AT+CGACT?\r\n";
    struct { long type; unsigned char data[4097]; } response;
    int (*send_request)(int, const char *, int, int, int);
    void *nv, *softap, *atutils;
    int key, queue = -1, i, length, result = 1;

    nv = dlopen("/lib/libnvram.so", 0x101);
    softap = nv ? dlopen("/lib/libsoftap.so", 0x101) : 0;
    atutils = softap ? dlopen("/lib/libatutils.so", 0x101) : 0;
    send_request = atutils ? dlsym(atutils, "send_app_req") : 0;
    if (!send_request) return 2;
    for (key = 4659; key >= 4402; key--) {
        queue = msgget(key, 01000 | 02000 | 0600);
        if (queue >= 0) break;
    }
    if (queue < 0) return 3;
    send_request(key, command, sizeof(command) - 1, 0, 1);
    for (i = 0; i < 100; i++) {
        length = msgrcv(queue, &response, sizeof(response.data) - 1, 0, 04000 | 010000);
        if (length >= 16 && response.data[8] == 0x2f && response.data[9] == 0x15) {
            length -= 16;
            while (length && response.data[15 + length] == 0) length--;
            if (write(1, response.data + 16, length) == length) result = 0;
            break;
        }
        usleep(100000);
    }
    msgctl(queue, 0, 0);
    return result;
}

__asm__(".global _start\n_start:\n bl probe\n mov r7, #1\n svc #0\n");
