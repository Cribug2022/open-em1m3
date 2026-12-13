/* Linker script for E-M1 Mark III SD-Card External LUT UI Module (lut_module.bin).
 * Fixed-Address Flat Binary bound directly to firmware's 32KB Cache-Line-aligned
 * static RAM buffer `g_lut_module_ram` (0x60580000..0x60588000, verified unused 0xFF
 * inside Section 2's 107KB free cave — zero collision with stock BSS or heap!).
 */

OUTPUT_FORMAT("elf32-am33lin", "elf32-am33lin", "elf32-am33lin")
OUTPUT_ARCH(mn10300)

MEMORY
{
    LUT_MODULE_RAM (rwx) : ORIGIN = 0x60580000, LENGTH = 32K
}

SECTIONS
{
    .header 0x60580000 : ALIGN(32)
    {
        KEEP(*(.header))       /* 32B EM13LUTM header + 24B entry jump table */
    } > LUT_MODULE_RAM

    .text : ALIGN(4)
    {
        *(.text*)
    } > LUT_MODULE_RAM

    .rodata : ALIGN(4)
    {
        *(.rodata*)            /* Pre-rendered S9 Chinese/ASCII 1-bit bitmaps */
    } > LUT_MODULE_RAM

    .data : ALIGN(4)
    {
        *(.data*)
    } > LUT_MODULE_RAM

    .bss (NOLOAD) : ALIGN(4)
    {
        *(.bss*)
        *(COMMON)
    } > LUT_MODULE_RAM

    _lut_module_end = .;
    ASSERT(_lut_module_end <= 0x60588000, "lut_module.bin exceeds 32KB g_lut_module_ram!")
}
