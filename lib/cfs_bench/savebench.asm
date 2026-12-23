; SPDX-License-Identifier: GPL-2.0-or-later
; savebench.asm - times KERNAL SAVEs to an IDE64 disk and leaves the timings on it
;
; Runs by itself after RUN: saves the test files listed in save_table from the
; memory at DATA_START to device DEVICE, reads the jiffy clock (TI, 1/60 s) before and
; after each save, then saves the timing table itself as "RESULTS" on the same disk.
; The PC reads the disk image afterwards (cfs_image.py): where IDEDOS put each
; file tells how it searches for free sectors, and the jiffies how long it took.
;
; Build: 64tass -C -a -o savebench.prg savebench.asm

DEVICE     = 12            ; IDEDOS's first drive
DATA_START = $2000         ; what is saved: whatever RAM holds there
TI_CLOCK   = $a0           ; KERNAL jiffy clock, 3 bytes, high byte first
SAVE_PTR   = $fb           ; zero-page pointer SAVE reads the start address from

SETLFS     = $ffba         ; A: logical file, X: device, Y: secondary address
SETNAM     = $ffbd         ; A: name length, X/Y: name address
SAVE       = $ffd8         ; A: zero-page start pointer, X/Y: end address + 1
OPEN       = $ffc0         ; opens the file SETLFS/SETNAM describe
CLOSE      = $ffc3         ; A: logical file to close

.weak
CD_FIRST   = 0             ; -D CD_FIRST=1: change to folder SUB before the tests
.endweak

        * = $0801
; BASIC line: 10 SYS2061
        .word basic_end, 10
        .byte $9e
        .text "2061"
        .byte 0
basic_end
        .word 0

; ----------------------------------------------------------------------------------
; main: runs every test of save_table, then saves the results
; ----------------------------------------------------------------------------------
main
.if CD_FIRST
        ; step 0: CD:SUB through the command channel, so the tests save into SUB
        lda #15
        ldx #DEVICE
        ldy #15
        jsr SETLFS
        lda #cd_command_end-cd_command
        ldx #<cd_command
        ldy #>cd_command
        jsr SETNAM
        jsr OPEN
        lda #15
        jsr CLOSE
.fi
        ldx #0
        stx test_index
_next_test
        ; step 1: the test's name and end address from save_table (4 bytes a test)
        lda test_index
        asl a
        asl a
        tax
        lda save_table,x       ; name length, 0 = no more tests
        beq _all_done
        sta name_length
        lda save_table+1,x     ; low byte of the name's address
        sta name_low
        lda save_table+3,x     ; high byte of the end address (+1); low byte is 0
        sta end_high
        lda save_table+2,x
        sta name_high

        ; step 2: time stamp before the save
        jsr read_clock
        jsr store_stamp

        ; step 3: the save itself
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
        ; the KERNAL status (carry = failed, A = error) goes in the table too
        lda #0
        rol a
        sta status_byte

        ; step 4: time stamp after the save, and the status
        jsr read_clock
        jsr store_stamp
        ldy stamp_offset
        lda status_byte
        sta results,y
        iny
        sty stamp_offset

        inc test_index
        jmp _next_test

_all_done
        ; step 5: save the results table as RESULTS (PRG, from results)
        lda #1
        ldx #DEVICE
        ldy #0
        jsr SETLFS
        lda #results_name_end-results_name
        ldx #<results_name
        ldy #>results_name
        jsr SETNAM
        lda #<results
        sta SAVE_PTR
        lda #>results
        sta SAVE_PTR+1
        lda #SAVE_PTR
        ldx #<results_end
        ldy #>results_end
        jsr SAVE
        ; done: wait here until VICE's cycle limit ends the run
_forever
        jmp _forever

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
; save_table: one test per 4 bytes: name length, name address (low, high), and the
; high byte of the end address + 1 (saves run from DATA_START to there).
; ----------------------------------------------------------------------------------
save_table
        .byte name1_end-name1, <name1, >name1, $28   ; 2 KB
        .byte name2_end-name2, <name2, >name2, $60   ; 16 KB
        .byte name3_end-name3, <name3, >name3, $28   ; 2 KB
        .byte name4_end-name4, <name4, >name4, $a0   ; 32 KB
        .byte 0

name1   .text "T1"
name1_end
name2   .text "T2"
name2_end
name3   .text "T3"
name3_end
name4   .text "T4"
name4_end
results_name
        .text "RESULTS"
results_name_end
cd_command
        .text "CD:SUB"
cd_command_end

; variables
test_index   .byte 0       ; which test of save_table runs
name_length  .byte 0       ; the current test's name length
name_low     .byte 0       ; its name address
name_high    .byte 0
end_high     .byte 0       ; high byte of its end address + 1
status_byte  .byte 0       ; 1 when SAVE returned with carry set (failed)
clock_copy   .fill 3       ; the jiffy clock as read_clock found it
stamp_offset .byte 0       ; where the next stamp goes in results

; results: per test 7 bytes: clock before (3), clock after (3), status (1)
results
        .fill 7*8, 0
results_end
