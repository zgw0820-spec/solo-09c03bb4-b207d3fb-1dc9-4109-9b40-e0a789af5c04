; =============================================================================
; GSB two-round boot drill guest — a freestanding 16-bit x86 MBR boot sector.
;
; This 512-byte sector is embedded at LBA 0 of the *bootable sample product*
; disk chain (source RAW chassis sector 0; reproduced by the qcow2 diff).
; It is loaded by SeaBIOS and runs entirely in real mode (no kernel, no OS).
;
; Behaviour is stateful on the drill disk at MARKER_LBA:
;   * First boot  (marker sector empty): write MARKER_MAGIC to the marker LBA
;     via INT 13h extended write, read it back, print
;       GSB-WRITE-CONFIRM marker=GSB-DRILL-MARKER-V1 ...
;     on COM1 (0x3F8) and power the VM off via QEMU's 0x604 shutdown port
;     (graceful exit so the qcow2 overlay is flushed).
;   * Second boot (marker present): read the sector, verify the magic and
;     print
;       GSB-READBACK-MARKER marker=GSB-DRILL-MARKER-V1
;       GSB-READBACK-OK
;     then power off the same way.
;
; The orchestrator (app/guest_protocol.py) parses exactly these tokens; keep
; the strings in sync.  Assemble with:
;     nasm -f bin boot.asm -o boot-sector.bin
; (scripts/build_guest.py does this; the Docker image rebuilds it.)
; =============================================================================

MARKER_LBA   equ 61440          ; 30 MiB / 512 — an unused gap in the fixtures
MAGIC_LEN    equ 19             ; length of "GSB-DRILL-MARKER-V1"
BUF_WRITE    equ 0x8000         ; RAM write buffer (physical 0x8000:0000)
BUF_READ     equ 0x8200         ; RAM read/verify buffer (physical 0x8200:0000)
COM1_LSR     equ 0x3FD

org 0x7C00
bits 16

start:
    cli
    xor ax, ax
    mov ds, ax
    mov es, ax
    mov ss, ax
    mov sp, 0x7C00              ; stack grows down just below the boot sector
    sti
    mov [boot_drive], dl        ; BIOS hands the boot drive number in DL (0x80)

    mov si, msg_banner
    call serial_puts

    ; --- Read the marker sector to decide which phase this boot is ----------
    call marker_read
    mov si, BUF_READ
    mov di, marker_magic
    mov cx, MAGIC_LEN
    cld
    repe cmpsb
    je phase_read

phase_write:
    mov si, msg_phase_write
    call serial_puts

    ; Build the marker record in BUF_WRITE: zero the whole sector, then copy
    ; the canonical magic at its start.
    mov di, BUF_WRITE
    xor ax, ax
    mov cx, 512
    rep stosb
    mov si, marker_magic
    mov di, BUF_WRITE
    mov cx, MAGIC_LEN
    rep movsb

    call marker_write

    ; Read the sector back and compare it with what we wrote.
    call marker_read
    mov si, BUF_WRITE
    mov di, BUF_READ
    mov cx, 512
    repe cmpsb
    je write_verified
    mov si, msg_error
    call serial_puts
    jmp hang_forever

write_verified:
    mov si, msg_write_confirm
    call serial_puts
    mov si, msg_shutdown
    call serial_puts
    jmp poweroff

phase_read:
    mov si, msg_phase_read
    call serial_puts
    mov si, msg_readback
    call serial_puts
    mov si, msg_readback_ok
    call serial_puts
    mov si, msg_shutdown
    call serial_puts
    jmp poweroff

; ---------------------------------------------------------------------------
; Serial output: COM1, poll THR-empty (LSR bit 5).  The 16550 is at its
; reset state and QEMU's serial chardev consumes THR writes directly, so no
; baud/line setup is required.
; ---------------------------------------------------------------------------
serial_putc:                    ; char in AL
    push dx
    push ax                     ; preserve the character across the LSR read
.wait_thr:
    mov dx, 0x3FD               ; line status register
    in al, dx
    test al, 0x20               ; THR empty?
    jz .wait_thr
    pop ax                      ; restore the character
    mov dx, 0x3F8               ; COM1 transmit holding register
    out dx, al
    pop dx
    ret

serial_puts:                    ; NUL-terminated string at DS:SI
    push ax
    push si
.loop:
    lodsb
    test al, al
    jz .done
    call serial_putc
    jmp .loop
.done:
    pop si
    pop ax
    ret

; ---------------------------------------------------------------------------
; INT 13h extended disk access (LBA), DAPs below
; ---------------------------------------------------------------------------
marker_read:
    mov dl, [boot_drive]
    mov si, dap_read
    mov ah, 0x42                ; Extended Read Sectors
    int 0x13
    jc disk_error
    ret

marker_write:
    mov dl, [boot_drive]
    mov si, dap_write
    mov ah, 0x43                ; Extended Write Sectors
    mov al, 0x00                ; no write verification
    int 0x13
    jc disk_error
    ret

disk_error:
    mov si, msg_error
    call serial_puts
hang_forever:
    cli
.halt:
    hlt
    jmp .halt

; ---------------------------------------------------------------------------
; Power off via QEMU's graceful shutdown port 0x604 (write 0x2000).  QEMU
; then runs its normal shutdown path: the main loop exits and all block
; images are closed/flushed, so the marker written to the qcow2 drill overlay
; is durable for the second boot.  If the port is not handled we fall through
; to a halt loop; the service watchdog kills QEMU and reports the round as
; timed out.  (Do NOT also use isa-debug-exit here: its synchronous exit()
; would abort before the block flush and lose the overlay writes.)
; ---------------------------------------------------------------------------
poweroff:
    mov dx, 0x604
    mov ax, 0x2000
    out dx, ax                 ; QEMU graceful power-off request (exit code 0)
    jmp hang_forever

; ---------------------------------------------------------------------------
; Data
; ---------------------------------------------------------------------------
boot_drive: db 0

dap_read:
    db 0x10                     ; DAP size (16)
    db 0x00                     ; reserved
    dw 1                        ; number of sectors
    dw BUF_READ                 ; buffer offset
    dw 0x0000                   ; buffer segment
    dq MARKER_LBA               ; starting LBA

dap_write:
    db 0x10
    db 0x00
    dw 1
    dw BUF_WRITE
    dw 0x0000
    dq MARKER_LBA

marker_magic:     db "GSB-DRILL-MARKER-V1"
msg_banner:       db "GSB-DRILL-GUEST-V1", 13, 10, 0
msg_phase_write:  db "GSB-BOOT phase=write", 13, 10, 0
msg_write_confirm: db "GSB-WRITE-CONFIRM marker=GSB-DRILL-MARKER-V1", 13, 10, 0
msg_phase_read:   db "GSB-BOOT phase=read", 13, 10, 0
msg_readback:     db "GSB-READBACK-MARKER marker=GSB-DRILL-MARKER-V1", 13, 10, 0
msg_readback_ok:  db "GSB-READBACK-OK", 13, 10, 0
msg_shutdown:     db "GSB-GUEST-SHUTDOWN", 13, 10, 0
msg_error:        db "GSB-GUEST-ERROR", 13, 10, 0

times 510 - ($ - $$) db 0
dw 0xAA55                       ; x86 boot signature
