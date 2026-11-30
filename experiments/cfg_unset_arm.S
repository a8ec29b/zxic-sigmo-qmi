/* Minimal recovery utility: cfg_unset(argv[1]) through the device NV library. */
.syntax unified
.text
.global _start
.type _start,%function
_start:
    ldr r0, [sp, #8]
    bl cfg_unset
    mov r7, #1
    svc #0
