; Fault guest #2 for scripts/drill_fault_check.py: behaves like the GOOD
; guest's WRITE phase on EVERY boot — it writes the canonical marker, prints
; GSB-WRITE-CONFIRM and powers off cleanly (0x604) — but it never performs the
; read-back phase and never prints GSB-READBACK-MARKER/OK.
;
; Against the two-round drill this makes round 1 pass and round 2 fail with
; "missing read-back marker", proving the page/API attributes the failure to
; the SECOND boot.
;
; Assembled by scripts/drill_fault_check.py with:
;   nasm -f bin writeonly.asm -o writeonly.bin
MARKER_LBA equ 61440
MAGIC_LEN  equ 19
BUF_WRITE   equ 0x8000
BUF_READ    equ 0x8200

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
    mov [boot_drive], dl

    mov si, msg_banner
    call puts

    ; Build the marker record in BUF_WRITE (zero sector + magic at start).
    mov di, BUF_WRITE
    xor ax, ax
    mov cx, 512
    rep stosb
    mov si, magic
    mov di, BUF_WRITE
    mov cx, MAGIC_LEN
    rep movsb

    call write_sector
    call read_sector

    ; Verify the just-written sector.
    mov si, BUF_WRITE
    mov di, BUF_READ
    mov cx, 512
    repe cmpsb
    je write_ok
    mov si, msg_error
    call puts
    jmp halt

write_ok:
    mov si, msg_confirm
    call puts
    mov si, msg_shutdown
    call puts
    mov dx, 0x604
    mov ax, 0x2000
    out dx, ax                ; graceful QEMU shutdown (rc=0, flush)
halt:
    cli
    hlt
    jmp halt

; ---- serial ----
putc:                           ; char in AL
    push dx
    push ax
.wait:
    mov dx, 0x3FD
    in al, dx
    test al, 0x20
    jz .wait
    pop ax
    mov dx, 0x3F8
    out dx, al
    pop dx
    ret

puts:
    push ax
    push si
.loop:
    lodsb
    test al, al
    jz .done
    call putc
    jmp .loop
.done:
    pop si
    pop ax
    ret

; ---- INT 13h extended disk ----
read_sector:
    mov dl, [boot_drive]
    mov si, dap_read
    mov ah, 0x42
    int 0x13
    jc disk_error
    ret

write_sector:
    mov dl, [boot_drive]
    mov si, dap_write
    mov ah, 0x43
    mov al, 0x00
    int 0x13
    jc disk_error
    ret

disk_error:
    mov si, msg_error
    call puts
    jmp halt

boot_drive: db 0

dap_read:
    db 0x10, 0x00
    dw 1
    dw BUF_READ
    dw 0x0000
    dq MARKER_LBA

dap_write:
    db 0x10, 0x00
    dw 1
    dw BUF_WRITE
    dw 0x0000
    dq MARKER_LBA

magic:        db "GSB-DRILL-MARKER-V1"
msg_banner:   db "GSB-FAULT-WRITEONLY-GUEST-V1", 13, 10, 0
msg_confirm:  db "GSB-WRITE-CONFIRM marker=GSB-DRILL-MARKER-V1", 13, 10, 0
msg_shutdown: db "GSB-GUEST-SHUTDOWN", 13, 10, 0
msg_error:    db "GSB-GUEST-ERROR", 13, 10, 0

times 510 - ($ - $$) db 0
dw 0xAA55
