; SPDX-License-Identifier: GPL-2.0-or-later
; pcsave.asm - IDEDOS saves into an IDE64 .hdd on the PC, over PCLink
;
; Runs by itself (started from the monitor at $080d), on the PCLink device:
;   1. fills DATA_START..DATA_END with a pattern (byte i of page p = i + p)
;   2. CD:GAMES.HDD, SAVE "PCSAVED" (the pattern)
;   3. MD:VDIR, CD:VDIR, SAVE "INV" (the first 300 bytes), CD:<left arrow> (up)
;   4. S:FILE01
;   5. CD:<left arrow> (out of the image) and BRK
; The PC then checks the .hdd (cfs_bench/README.md): PCSAVED and VDIR/INV hold
; the pattern, FILE01 is gone, and both fscks find the disk clean.
;
; Build: 64tass -C -D DEVICE=n -o pcsave.prg pcsave.asm (no -a: names stay PETSCII)

.weak
DEVICE     = 5             ; the PCLink device number set in IDEDOS's setup
.endweak
DATA_START = $2000         ; the pattern saved
DATA_END   = $4000         ; (exclusive) 8 KB
SAVE_PTR   = $fb           ; zero-page pointer SAVE reads the start address from
FILL_PTR   = $fd           ; zero-page pointer for the fill loop

SETLFS     = $ffba         ; A: logical file, X: device, Y: secondary address
SETNAM     = $ffbd         ; A: name length, X/Y: name address
OPEN       = $ffc0
CLOSE      = $ffc3         ; A: logical file
SAVE       = $ffd8         ; A: zero-page start pointer, X/Y: end address + 1

        * = $0801
; BASIC line: 10 SYS2061
        .word basic_end, 10
        .byte $9e
        .text "2061"
        .byte 0
basic_end
        .word 0

; ----------------------------------------------------------------------------------
; main: the five steps above; the KERNAL carry of each save goes in save_status
; ----------------------------------------------------------------------------------
main
        ; step 1: the pattern
        lda #<DATA_START
        sta FILL_PTR
        lda #>DATA_START
        sta FILL_PTR+1
_fill_page
        ldy #0
_fill
        tya
        clc
        adc FILL_PTR+1         ; byte i of page p = i + p
        sta (FILL_PTR),y
        iny
        bne _fill
        inc FILL_PTR+1
        lda FILL_PTR+1
        cmp #>DATA_END
        bne _fill_page

        ; step 2: into the image, save the pattern
        lda #<cmd_cd_image
        ldx #>cmd_cd_image
        ldy #cmd_cd_image_end-cmd_cd_image
        jsr command
        lda #<name_saved
        ldx #>name_saved
        ldy #name_saved_end-name_saved
        jsr set_name
        ldx #<DATA_END
        ldy #>DATA_END
        jsr save_it
        sta save_status

        ; step 3: a new folder, a small file in it, back up
        lda #<cmd_md
        ldx #>cmd_md
        ldy #cmd_md_end-cmd_md
        jsr command
        lda #<cmd_cd_vdir
        ldx #>cmd_cd_vdir
        ldy #cmd_cd_vdir_end-cmd_cd_vdir
        jsr command
        lda #<name_inv
        ldx #>name_inv
        ldy #name_inv_end-name_inv
        jsr set_name
        ldx #<(DATA_START+300)
        ldy #>(DATA_START+300)
        jsr save_it
        sta save_status+1
        lda #<cmd_up
        ldx #>cmd_up
        ldy #cmd_up_end-cmd_up
        jsr command

        ; step 4: scratch FILE01
        lda #<cmd_scratch
        ldx #>cmd_scratch
        ldy #cmd_scratch_end-cmd_scratch
        jsr command

        ; step 5: out of the image, then stop for the monitor
        lda #<cmd_up
        ldx #>cmd_up
        ldy #cmd_up_end-cmd_up
        jsr command
        brk

; ----------------------------------------------------------------------------------
; set_name: SETLFS 1,DEVICE,0 and SETNAM. A/X: name address (low/high), Y: length
; ----------------------------------------------------------------------------------
set_name
        sta _low+1             ; self-modified: the name's address for SETNAM
        stx _high+1
        tya
        pha
        lda #1
        ldx #DEVICE
        ldy #0
        jsr SETLFS
        pla
_low    ldx #0
_high   ldy #0
        jmp SETNAM

; ----------------------------------------------------------------------------------
; save_it: SAVE from DATA_START to X/Y (exclusive). Returns A = 0 when it worked,
; else 1 (the KERNAL's carry).
; ----------------------------------------------------------------------------------
save_it
        lda #<DATA_START
        sta SAVE_PTR
        lda #>DATA_START
        sta SAVE_PTR+1
        lda #SAVE_PTR
        jsr SAVE
        lda #0
        rol a                  ; carry set = failed
        rts

; ----------------------------------------------------------------------------------
; command: sends a DOS command. A/X: its address (low/high), Y: its length
; ----------------------------------------------------------------------------------
command
        sta _low+1             ; self-modified: the command's address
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

name_saved  .text "PCSAVED"
name_saved_end
name_inv    .text "INV"
name_inv_end
cmd_cd_image .text "CD:GAMES.HDD"
cmd_cd_image_end
cmd_md      .text "MD:VDIR"
cmd_md_end
cmd_cd_vdir .text "CD:VDIR"
cmd_cd_vdir_end
cmd_up      .text "CD:", $5f      ; $5f: the left arrow, "up one folder"
cmd_up_end
cmd_scratch .text "S:FILE01"
cmd_scratch_end

save_status .byte $ff, $ff     ; the two saves: 0 = worked
