; SPDX-License-Identifier: GPL-2.0-or-later
; dosbench.asm - what IDEDOS does on scratch, and how far a folder grows
;
; Runs by itself (started from the monitor at $080d), on device 12:
;   1. saves A (16 KB) and B (2 KB) from DATA_START, then sends S:A
;   2. sends MD:BIG and CD:BIG, then saves 1-byte files N0000, N0001, ... into
;      BIG until a save fails or MAX_FILES are saved; the number saved and the
;      error channel's message after the failure go into the results
;   3. sends CD:// (back to the root) and saves the results as RESULTS
; The PC reads the disk afterwards (cfs_image.py): where A's sectors went
; (still used, freed, or a %DELETED  FILES% entry) and how many sectors BIG has.
;
; Build: 64tass -C -o dosbench.prg dosbench.asm (no -a: names stay PETSCII)

DEVICE     = 12            ; IDEDOS's first drive
DATA_START = $2000         ; what is saved: whatever RAM holds there
MAX_FILES  = 1100          ; more than 64 folder sectors of 16 entries hold
SAVE_PTR   = $fb           ; zero-page pointer SAVE reads the start address from
STATUS     = $90           ; KERNAL I/O status

SETLFS     = $ffba         ; A: logical file, X: device, Y: secondary address
SETNAM     = $ffbd         ; A: name length, X/Y: name address
OPEN       = $ffc0
CLOSE      = $ffc3         ; A: logical file
CHKIN      = $ffc6         ; X: logical file to read from
CLRCHN     = $ffcc
CHRIN      = $ffcf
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
; main: the three steps above
; ----------------------------------------------------------------------------------
main
        ; step 1: A and B, then scratch A
        lda #<name_a
        ldx #>name_a
        ldy #1
        jsr set_name
        lda #$60               ; A: $2000-$5fff, 16 KB
        jsr save_it
        lda #<name_b
        ldx #>name_b
        ldy #1
        jsr set_name
        lda #$28               ; B: $2000-$27ff, 2 KB
        jsr save_it
        lda #<cmd_scratch
        ldx #>cmd_scratch
        ldy #cmd_scratch_end-cmd_scratch
        jsr command

        ; step 2: a folder BIG filled with 1-byte files
        lda #<cmd_md
        ldx #>cmd_md
        ldy #cmd_md_end-cmd_md
        jsr command
        lda #<cmd_cd
        ldx #>cmd_cd
        ldy #cmd_cd_end-cmd_cd
        jsr command
_next_file
        lda #<name_n
        ldx #>name_n
        ldy #name_n_end-name_n
        jsr set_name
        lda #0                 ; end high byte 0: save_it saves $2000-$2000 (1 byte)
        jsr save_it
        bcs _failed
        inc saved
        bne +
        inc saved+1
+       jsr next_name
        lda saved+1
        cmp #>MAX_FILES
        bne _next_file
        lda saved
        cmp #<MAX_FILES
        bne _next_file
        jmp _results
_failed
        ; the error channel's message, up to 40 characters
        lda #15
        ldx #DEVICE
        ldy #15
        jsr SETLFS
        lda #0
        jsr SETNAM
        jsr OPEN
        ldx #15
        jsr CHKIN
        ldy #0
_read
        jsr CHRIN
        sta message,y
        iny
        lda STATUS
        bne _read_done
        cpy #40
        bne _read
_read_done
        jsr CLRCHN
        lda #15
        jsr CLOSE

        ; step 3: back to the root, save the results
_results
        lda #<cmd_root
        ldx #>cmd_root
        ldy #cmd_root_end-cmd_root
        jsr command
        lda #1
        ldx #DEVICE
        ldy #0
        jsr SETLFS
        lda #results_name_end-results_name
        ldx #<results_name
        ldy #>results_name
        jsr SETNAM
        lda #<saved
        sta SAVE_PTR
        lda #>saved
        sta SAVE_PTR+1
        lda #SAVE_PTR
        ldx #<results_end
        ldy #>results_end
        jsr SAVE
        brk                    ; done: the monitor shows the BRK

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
; save_it: SAVE from DATA_START to A*256 (exclusive); A = 0 saves one byte.
; Returns the KERNAL's carry (set = failed).
; ----------------------------------------------------------------------------------
save_it
        tay
        ldx #0
        cpy #0
        bne +
        ldx #<(DATA_START+1)   ; one byte: end = DATA_START + 1
        ldy #>DATA_START
+       lda #<DATA_START
        sta SAVE_PTR
        lda #>DATA_START
        sta SAVE_PTR+1
        lda #SAVE_PTR
        jmp SAVE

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

; ----------------------------------------------------------------------------------
; next_name: counts the four digits of name_n up by one (decimal, in PETSCII)
; ----------------------------------------------------------------------------------
next_name
        ldx #3
_digit
        inc name_digits,x
        lda name_digits,x
        cmp #"9"+1
        bne _done
        lda #"0"
        sta name_digits,x
        dex
        bpl _digit
_done
        rts

name_a      .text "A"
name_b      .text "B"
name_n      .text "N"
name_digits .text "0000"
name_n_end
cmd_scratch .text "S:A"
cmd_scratch_end
cmd_md      .text "MD:BIG"
cmd_md_end
cmd_cd      .text "CD:BIG"
cmd_cd_end
cmd_root    .text "CD://"
cmd_root_end
results_name .text "RESULTS"
results_name_end

; the results: what RESULTS holds
saved       .word 0            ; files saved into BIG
message     .fill 40, 0        ; the error channel after the failed save
results_end
