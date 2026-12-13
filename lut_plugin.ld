/* Linker script for E-M1 Mark III SD-Card External LUT Plugin (lut_plugin.bin).
 * Fixed-Address Flat Binary bound directly to Clean Base Firmware's 32KB
 * Cache-Line-aligned RAM slot `g_plugin_ram` (0x60580000..0x60588000).
 *
 * ZERO ELF relocations; ALL firmware calls go strictly through `CoreAPI*` in `a0`.
 */

OUTPUT_FORMAT("elf32-am33lin", "elf32-am33lin", "elf32-am33lin")
OUTPUT_ARCH(mn10300)

MEMORY
{
    PLUGIN_RAM (rwx) : ORIGIN = 0x60580000, LENGTH = 32K
}

SECTIONS
{
    .header 0x60580000 : ALIGN(32)
    {
        KEEP(*(.header))       /* 32B EM13PLG1 header + 16B entry table */
    } > PLUGIN_RAM

    .text : ALIGN(4)
    {
        *(.text*)
    } > PLUGIN_RAM

    .rodata : ALIGN(4)
    {
        *(.rodata*)            /* Minimalist HUD glyphs (small + bold ASCII, chevrons) */
    } > PLUGIN_RAM

    .data : ALIGN(4)
    {
        *(.data*)              /* Static config/trace buffers (zero stack bloat!) */
    } > PLUGIN_RAM

    _plugin_end = .;
    ASSERT(_plugin_end <= 0x60588000, "lut_plugin.bin exceeds 32KB g_plugin_ram!")
}
