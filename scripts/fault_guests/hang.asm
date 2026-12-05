; Fault guest #1 for scripts/drill_fault_check.py: a valid MBR that prints a
; banner and then halts forever WITHOUT writing the marker and WITHOUT
; powering off.  The drill watchdog must kill round 1 and the report must
; attribute the failure to the FIRST boot (timeout).
;
; Assembled by scripts/drill_fault_check.py with:
;   nasm -f bin hang.asm -o hang.bin
org 0x7C00
bits 16

start:
    cli
    xor ax, ax
    mov ds, ax
    mov es, ax
    mov ss, ax
    mov sp, 0x7C00
    sti
    mov si, msg
    call puts
halt:
    cli
    hlt
    jmp halt

; puts: NUL-terminated string at DS:SI (character in AL is preserved)
puts:
    push ax
    push dx
    push si
.loop:
    lodsb
    test al, al
    jz .done
    push ax
.wait:
    mov dx, 0x3FD
    in al, dx
    test al, 0x20
    jz .wait
    pop ax
    mov dx, 0x3F8
    out dx, al
    jmp .loop
.done:
    pop si
    pop dx
    pop ax
    ret

msg: db "GSB-FAULT-HANG guest halted without marker or shutdown", 13, 10, 0

times 510 - ($ - $$) db 0
dw 0xAA55
