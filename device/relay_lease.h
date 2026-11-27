/* Monotonic seconds; unsigned subtraction also handles clock counter wrap. */
static int lease_expired(unsigned long now, unsigned long last_contact) {
    return now - last_contact >= 15;
}
