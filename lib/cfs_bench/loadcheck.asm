; SPDX-License-Identifier: GPL-2.0-or-later
; loadcheck.asm - IDEDOS loads files the PC wrote into a CFS image
;
; Runs by itself (started from the monitor at $080d), on device 12:
;   1. LOAD "PCFILE",12,1   (to its own load address)
;   2. CD:PCDIR, then LOAD "PCIN",12,1
;   3. CD:// and BRK; the KERNAL status of each load is at load_status
; The PC then saves the loaded memory from the monitor and compares it with
; what it wrote (cfs_bench/README.md).
;
; Build: 64tass -C -o loadcheck.prg loadcheck.asm (no -a: names stay PETSCII)

DEVICE     = 12            ; IDEDOS's first drive

SETLFS     = $ffba         ; A: logical file, X: device, Y: secondary address
SETNAM     = $ffbd         ; A: name length, X/Y: name address
OPEN       = $ffc0
CLOSE      = $ffc3         ; A: logical file
LOAD       = $ffd5         ; A: 0 = load; with secondary address 1, to the file's address

        * = $0801
; BASIC line: 10 SYS2061
        .word basic_end, 10
        .byte $9e
        .text "2061"
        .byte 0
basic_end
        .word 0

; ----------------------------------------------------------------------------------
; main: the three steps above
; ----------------------------------------------------------------------------------
main
        ; step 1: PCFILE from the root
        lda #name_file_end-name_file
        ldx #<name_file
        ldy #>name_file
        jsr load_it
        sta load_status

        ; step 2: PCIN from the folder PCDIR
        lda #<cmd_cd
        ldx #>cmd_cd
        ldy #cmd_cd_end-cmd_cd
        jsr command
        lda #name_in_end-name_in
        ldx #<name_in
        ldy #>name_in
        jsr load_it
        sta load_status+1

        ; step 3: back to the root, then stop for the monitor
        lda #<cmd_root
        ldx #>cmd_root
        ldy #cmd_root_end-cmd_root
        jsr command
        brk

; ----------------------------------------------------------------------------------
; load_it: LOAD name,DEVICE,1. A: name length, X/Y: name address.
; Returns A = 0 when the load worked, else the KERNAL error (carry set).
; ----------------------------------------------------------------------------------
load_it
        jsr SETNAM
        lda #1
        ldx #DEVICE
        ldy #1                 ; secondary address 1: to the address in the file
        jsr SETLFS
        lda #0                 ; 0 = load, not verify
        jsr LOAD
        bcs _failed
        lda #0
_failed
        rts

; ----------------------------------------------------------------------------------
; command: sends a DOS command. A/X: its address (low/high), Y: its length
; ----------------------------------------------------------------------------------
command
        sta _low+1             ; self-modified: the command's address for SETNAM
        stx _high+1
        tya
        pha
        lda #15
        ldx #DEVICE
        ldy #15
        jsr SETLFS
        pla
_low    ldx #0
_high   ldy #0
        jsr SETNAM
        jsr OPEN
        lda #15
        jmp CLOSE

name_file   .text "PCFILE"
name_file_end
name_in     .text "PCIN"
name_in_end
cmd_cd      .text "CD:PCDIR"
cmd_cd_end
cmd_root    .text "CD://"
cmd_root_end

load_status .byte $ff, $ff     ; the two loads: 0 = worked
