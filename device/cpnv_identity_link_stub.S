/* The device supplies the actual libcpnv.so at runtime. */
.syntax unified
.text
.global cpnv_NvItemRead
.type cpnv_NvItemRead,%function
cpnv_NvItemRead:
    bx lr
