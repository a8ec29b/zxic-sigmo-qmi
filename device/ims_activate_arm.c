/* Ask the firmware to establish the IMS PDP through its private IPC queue. */
extern void *dlopen(const char *, int);
extern void *dlsym(void *, const char *);
extern int msgget(int, int);
extern int msgctl(int, int, void *);
extern int msgrcv(int, void *, unsigned int, long, int);
extern int usleep(unsigned int);

static int has_line(const unsigned char *text, int length, const char *value)
{
    int i, j;
    for (i = 0; i < length; i++) {
        if (i && text[i - 1] != '\r' && text[i - 1] != '\n') continue;
        for (j = 0; value[j] && i + j < length && text[i + j] == value[j]; j++) {}
        if (!value[j] && (i + j == length || text[i + j] == '\r' || text[i + j] == '\n' || text[i + j] == 0))
            return 1;
    }
    return 0;
}

static int has_cme_error(const unsigned char *text, int length)
{
    static const char prefix[] = "+CME ERROR:";
    int i, j;
    for (i = 0; i < length; i++) {
        if (i && text[i - 1] != '\r' && text[i - 1] != '\n') continue;
        for (j = 0; prefix[j] && i + j < length && text[i + j] == prefix[j]; j++) {}
        if (!prefix[j]) return 1;
    }
    return 0;
}

int run(int argc, char **argv)
{
    static const char command[] = "AT+ZPDPACT=0,\"IPV4V6\",\"ims\",0,1,1,0,\"\",\"\",\"\",0,1\r\n";
    static const char prefix[] = "AT+ZPDPACT=0,\"IPV4V6\",\"";
    static const char suffix[] = "\",0,0,0,0,\"\",\"\",\"\",0,1\r\n";
    static const char query[] = "AT+CGACT?\r\n";
    char data_command[160];
    const char *request = command;
    struct { long type; unsigned char data[4096]; } response;
    int (*send_request)(int, const char *, int, int, int);
    void *nv, *softap, *atutils;
    int key, queue = -1, i, j, length, request_length = sizeof(command) - 1, result = 5, check = 0;

    if (argc == 2 && argv[1][0] == 'c' && argv[1][1] == 'h' && argv[1][2] == 'e' &&
        argv[1][3] == 'c' && argv[1][4] == 'k' && argv[1][5] == 0) check = 1;
    else if (argc == 3 && argv[1][0] == 'd' && argv[1][1] == 'a' && argv[1][2] == 't' &&
             argv[1][3] == 'a' && argv[1][4] == 0) {
        for (i = 0; argv[2][i]; i++) {
            char c = argv[2][i];
            if (i >= 100 || !((c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') ||
                              (c >= '0' && c <= '9') || c == '.' || c == '-')) return 6;
        }
        if (!i) return 6;
        for (j = 0; prefix[j]; j++) data_command[j] = prefix[j];
        for (i = 0; argv[2][i]; i++) data_command[j++] = argv[2][i];
        for (i = 0; suffix[i]; i++) data_command[j++] = suffix[i];
        request = data_command;
        request_length = j;
    } else if (argc != 1) return 6;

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
    if (check) send_request(key, query, sizeof(query) - 1, 0, 1);
    else send_request(key, request, request_length, 60, 1);
    for (i = 0; i < 150; i++) {
        length = msgrcv(queue, &response, sizeof(response.data), 0, 04000 | 010000);
        if (!check && length >= 28 && response.data[8] == 0x9b && response.data[9] == 0x15) {
            result = 0;
            break;
        }
        if (length >= 16 && response.data[8] == 0x2f && response.data[9] == 0x15) {
            if (has_line(response.data + 16, length - 16, "OK")) {
                result = 0;
                break;
            }
            if (has_line(response.data + 16, length - 16, "ERROR") ||
                has_cme_error(response.data + 16, length - 16)) {
                result = 4;
                break;
            }
        }
        usleep(100000);
    }
    msgctl(queue, 0, 0);
    return result;
}

__asm__(".global _start\n_start:\n ldr r0, [sp]\n add r1, sp, #4\n bl run\n mov r7, #1\n svc #0\n");
