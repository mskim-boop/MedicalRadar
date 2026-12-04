/* HIL only. The forward sample needs its own calibration, so embed the
 * verified fixture in the test app's flash. The device slot remains centered. */
    .section .rodata.hil_forward, "a"
    .balign 4
    .global hil_forward_start
hil_forward_start:
    .incbin ".pio/hil-forward.hrp2"
    .global hil_forward_end
hil_forward_end:
