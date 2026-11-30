/* Link-time stub; the device loads its own libnvram.so at runtime. */
.syntax unified
.text
.global cfg_unset
.type cfg_unset,%function
cfg_unset:
    bx lr
