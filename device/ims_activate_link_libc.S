.syntax unified
.text
.macro stub name
.global \name
.type \name,%function
\name:
    bx lr
.endm
stub msgget
stub msgctl
stub msgrcv
stub usleep
