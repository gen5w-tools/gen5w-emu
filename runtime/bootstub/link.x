ENTRY(_start)
MEMORY
{
    ROM (rx)  : ORIGIN = 0x00000000, LENGTH = 128K
    RAM (rwx) : ORIGIN = 0xc0070000, LENGTH = 60K
}

SECTIONS
{
    .text :
    {
        KEEP(*(.vectors))
        *(.text .text.*)
        *(.rodata .rodata.*)
        *(.data .data.*)
        *(.got .got.*)
        *(.glue_7 .glue_7t)
    } > ROM

    .bss (NOLOAD) :
    {
        *(.bss .bss.*)
        *(COMMON)
    } > RAM

    /DISCARD/ :
    {
        *(.comment)
        *(.note .note.*)
        *(.eh_frame .eh_frame_hdr)
        *(.ARM.extab .ARM.extab.*)
        *(.ARM.exidx .ARM.exidx.*)
    }
}
