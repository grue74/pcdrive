; SPDX-License-Identifier: GPL-2.0-or-later
; cdbench.asm - does the long free-sector search come back after a CD?
;
; Runs by itself: works through step_table, where a step either saves a file
; (KERNAL SAVE of DATA_START..end) or sends a command (CD) on channel 15 of
; DEVICE. Every step is timed with the jiffy clock (TI, 1/60 s). The timing
; table is saved as RESULTS at the end, in the folder the last step left
; current. On a disk from mkfull.py (root in full group 0, SUB further on):
; the root's first save pays for the full groups; the question is whether a
; save after CD:SUB and CD back to the root pays again.
;
; Build: 64tass -C -o cdbench.prg cdbench.asm   (no -a: names stay PETSCII)

DEVICE     = 12            ; IDEDOS's first drive
DATA_START = $2000         ; what is saved: whatever RAM holds there
TI_CLOCK   = $a0           ; KERNAL jiffy clock, 3 bytes, high byte first
SAVE_PTR   = $fb           ; zero-page pointer SAVE reads the start address from

SETLFS     = $ffba         ; A: logical file, X: device, Y: secondary address
SETNAM     = $ffbd         ; A: name length, X/Y: name address
SAVE       = $ffd8         ; A: zero-page start pointer, X/Y: end address + 1
OPEN       = $ffc0         ; opens the file SETLFS/SETNAM describe
CLOSE      = $ffc3         ; A: logical file to close

STEP_END   = 0             ; step kinds in step_table
STEP_SAVE  = 1
STEP_CMD   = 2
LEFT_ARROW = $5f           ; PETSCII left arrow: CD:<left arrow> goes up one folder

        * = $0801
; BASIC line: 10 SYS2061
        .word basic_end, 10
        .byte $9e
        .text "2061"
        .byte 0
basic_end
        .word 0

; ----------------------------------------------------------------------------------
; main: runs every step of step_table, timing each, then saves the results
; ----------------------------------------------------------------------------------
main
        lda #0
        sta step_index
_next_step
        ; step 1: the step's 5 bytes from step_table: kind, name length, name
        ; address (low, high), high byte of the end address + 1 (saves only)
        lda step_index
        asl a
        asl a
        clc
        adc step_index         ; index * 5
        tax
        lda step_table,x
        beq _all_done          ; STEP_END
        sta step_kind
        lda step_table+1,x
        sta name_length
        lda step_table+2,x
        sta name_low
        lda step_table+3,x
        sta name_high
        lda step_table+4,x
        sta end_high

        ; step 2: time stamp before
        jsr read_clock
        jsr store_stamp

        ; step 3: the save or the command; status_byte = 1 when the KERNAL failed
        lda step_kind
        cmp #STEP_SAVE
        bne _command
        jsr save_file
        jmp _stamp_after
_command
        jsr send_command

_stamp_after
        ; step 4: time stamp after, and the status
        jsr read_clock
        jsr store_stamp
        ldy stamp_offset
        lda status_byte
        sta results,y
        iny
        sty stamp_offset

        inc step_index
        jmp _next_step

_all_done
        ; step 5: the results table as RESULTS (PRG, from results)
        lda #<results_name
        sta name_low
        lda #>results_name
        sta name_high
        lda #results_name_end-results_name
        sta name_length
        lda #<results
        sta SAVE_PTR
        lda #>results
        sta SAVE_PTR+1
        lda #1
        ldx #DEVICE
        ldy #0
        jsr SETLFS
        lda name_length
        ldx name_low
        ldy name_high
        jsr SETNAM
        lda #SAVE_PTR
        ldx #<results_end
        ldy #>results_end
        jsr SAVE
        ; done: wait here until VICE's cycle limit ends the run
_forever
        jmp _forever

; ----------------------------------------------------------------------------------
; save_file: SAVEs DATA_START up to end_high*256 as the file name_length/name_low/
; name_high on DEVICE. Sets status_byte (1 = carry set = failed). Clobbers A, X, Y.
; ----------------------------------------------------------------------------------
save_file
        lda #1
        ldx #DEVICE
        ldy #0
        jsr SETLFS
        lda name_length
        ldx name_low
        ldy name_high
        jsr SETNAM
        lda #<DATA_START
        sta SAVE_PTR
        lda #>DATA_START
        sta SAVE_PTR+1
        lda #SAVE_PTR
        ldx #0
        ldy end_high
        jsr SAVE
        lda #0
        rol a                  ; carry (failed) into bit 0
        sta status_byte
        rts

; ----------------------------------------------------------------------------------
; send_command: OPEN 15,DEVICE,15,"<the name>" and CLOSE 15: the name is a DOS
; command such as CD:SUB. Sets status_byte from OPEN's carry. Clobbers A, X, Y.
; ----------------------------------------------------------------------------------
send_command
        lda #15
        ldx #DEVICE
        ldy #15
        jsr SETLFS
        lda name_length
        ldx name_low
        ldy name_high
        jsr SETNAM
        jsr OPEN
        lda #0
        rol a                  ; carry (failed) into bit 0
        sta status_byte
        lda #15
        jsr CLOSE
        rts

; ----------------------------------------------------------------------------------
; read_clock: copies the jiffy clock to clock_copy with interrupts held off, so the
; three bytes belong together. Clobbers A.
; ----------------------------------------------------------------------------------
read_clock
        sei
        lda TI_CLOCK
        sta clock_copy
        lda TI_CLOCK+1
        sta clock_copy+1
        lda TI_CLOCK+2
        sta clock_copy+2
        cli
        rts

; ----------------------------------------------------------------------------------
; store_stamp: appends clock_copy (3 bytes) to results at stamp_offset.
; Clobbers A, X, Y.
; ----------------------------------------------------------------------------------
store_stamp
        ldy stamp_offset
        ldx #0
-       lda clock_copy,x
        sta results,y
        iny
        inx
        cpx #3
        bne -
        sty stamp_offset
        rts

; ----------------------------------------------------------------------------------
; step_table: 5 bytes a step: kind, name length, name address (low, high), and for
; a save the high byte of its end address + 1 (it runs from DATA_START to there).
; ----------------------------------------------------------------------------------
step_table
        .byte STEP_SAVE, r1_end-r1, <r1, >r1, $28        ; 2 KB into the root (first save)
        .byte STEP_SAVE, r2_end-r2, <r2, >r2, $28        ; 2 KB into the root again
        .byte STEP_CMD, cd_sub_end-cd_sub, <cd_sub, >cd_sub, 0
        .byte STEP_SAVE, s1_end-s1, <s1, >s1, $28        ; 2 KB into SUB
        .byte STEP_CMD, cd_up_end-cd_up, <cd_up, >cd_up, 0
        .byte STEP_SAVE, r3_end-r3, <r3, >r3, $28        ; 2 KB into the root after the CDs
        .byte STEP_SAVE, r4_end-r4, <r4, >r4, $28        ; and once more
        .byte STEP_END

r1      .text "R1"
r1_end
r2      .text "R2"
r2_end
s1      .text "S1"
s1_end
r3      .text "R3"
r3_end
r4      .text "R4"
r4_end
cd_sub  .text "CD:SUB"
cd_sub_end
cd_up   .text "CD:"
        .byte LEFT_ARROW
cd_up_end
results_name
        .text "RESULTS"
results_name_end

; variables
step_index   .byte 0       ; which step of step_table runs
step_kind    .byte 0       ; STEP_SAVE or STEP_CMD
name_length  .byte 0       ; the step's name (or command) length
name_low     .byte 0       ; its address
name_high    .byte 0
end_high     .byte 0       ; high byte of a save's end address + 1
status_byte  .byte 0       ; 1 when the KERNAL call returned with carry set (failed)
clock_copy   .fill 3       ; the jiffy clock as read_clock found it
stamp_offset .byte 0       ; where the next stamp goes in results

; results: per step 7 bytes: clock before (3), clock after (3), status (1)
results
        .fill 7*8, 0
results_end
