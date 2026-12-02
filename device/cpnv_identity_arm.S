/* Read the two identity NV items used by this firmware's AT handlers. */
.syntax unified
.text
.global _start
.type _start,%function
_start:
    movw r0, #0x6c64
    movt r0, #0x2a
    ldr r1, =buffer
    mov r2, #100
    bl cpnv_NvItemRead
    cmp r0, #0
    bne failed
    mov r0, #1
    ldr r1, =buffer
    mov r2, #100
    mov r7, #4
    svc #0
    movw r0, #0x6d2c
    movt r0, #0x2a
    ldr r1, =buffer
    mov r2, #32
    bl cpnv_NvItemRead
    cmp r0, #0
    bne failed
    mov r0, #1
    ldr r1, =buffer
    mov r2, #32
    mov r7, #4
    svc #0
    mov r0, #0
    b done
failed:
    mov r0, #1
done:
    mov r7, #1
    svc #0
.bss
.balign 4
buffer:
    .space 100
