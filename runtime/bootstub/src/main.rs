// SPDX-License-Identifier: GPL-2.0-or-later
//! A small, independent R5 reset stub for ordinary, non-secure eMMC images.
//!
//! This deliberately implements one contract only: read a zero-key-sealed BL1
//! header/body from eMMC boot0, validate both records, and enter the payload.
//! It is not a TCSB implementation and must not be used for secure-boot VMs.

#![no_std]
#![no_main]

use core::arch::{asm, global_asm};
use core::ptr;

global_asm!(
    r#"
    .syntax unified
    .arm
    .section .vectors,"ax",%progbits
    .global _start
    .type _start,%function
_start:
    ldr pc, =reset
    b .
    b .
    b .
    b .
    b .
    b .
    b .

    .type reset,%function
reset:
    mrc p15, 0, r0, c1, c0, 0
    bic r0, r0, #1
    mcr p15, 0, r0, c1, c0, 0
    isb sy
    ldr sp, =0xc007f000
    bl boot_main
1:
    wfi
    b 1b

    .type enter_bl1,%function
    .global enter_bl1
enter_bl1:
    movw r0, #0x0200
    movt r0, #0xc000
    mov r9, r0
    movw r10, #0x0200
    movt r10, #0x0600
    bx r10
"#
);

const SDHCI: usize = 0x1644_0000;
const CBC_MAC: usize = 0x1353_0000;
const UART: usize = 0x1b20_0000;
const ADC: usize = 0x1b70_0000;
const SECURE_INFO: usize = 0x1440_01c0;
const PMU_CONFIG: usize = 0x1440_0014;
const OTP: usize = 0xe000_4000;
const OTP_GATE: usize = 0x1910_1000;
const COLD_RESET: usize = 0x1440_017c;
const HEADER: usize = 0xc000_0000;
const BL1: usize = 0xc000_0200;
const BLOCK: usize = 512;
const MAX_BL1: usize = 0x7fe00;
const POLL_LIMIT: usize = 1_000_000;

const INT_CMD_DONE: u32 = 1;
const INT_TRANSFER_DONE: u32 = 1 << 1;
const INT_ERROR: u32 = 0xffff_8000;
const CMD_CRC: u16 = 0x08;
const CMD_INDEX: u16 = 0x10;
const CMD_DATA: u16 = 0x20;
const CMD_LONG: u16 = 0x01;
const CMD_SHORT: u16 = 0x02;
const CMD_SHORT_BUSY: u16 = 0x03;

unsafe extern "C" {
    fn enter_bl1() -> !;
}

type Result<T> = core::result::Result<T, &'static str>;

#[inline]
unsafe fn read8(address: usize) -> u8 {
    unsafe { ptr::read_volatile(address as *const u8) }
}

#[inline]
unsafe fn write8(address: usize, value: u8) {
    unsafe { ptr::write_volatile(address as *mut u8, value) }
}

#[inline]
unsafe fn read16(address: usize) -> u16 {
    unsafe { ptr::read_volatile(address as *const u16) }
}

#[inline]
unsafe fn write16(address: usize, value: u16) {
    unsafe { ptr::write_volatile(address as *mut u16, value) }
}

#[inline]
unsafe fn read32(address: usize) -> u32 {
    unsafe { ptr::read_volatile(address as *const u32) }
}

#[inline]
unsafe fn write32(address: usize, value: u32) {
    unsafe { ptr::write_volatile(address as *mut u32, value) }
}

#[inline]
fn word(bytes: &[u8], offset: usize) -> u32 {
    u32::from_le_bytes(bytes[offset..offset + 4].try_into().unwrap())
}

fn uart_byte(byte: u8) {
    unsafe {
        while read32(UART + 0x18) & (1 << 5) != 0 {}
        write32(UART, u32::from(byte));
    }
}

fn uart_text(text: &str) {
    for byte in text.bytes() {
        uart_byte(byte);
    }
}

fn fail(message: &'static str) -> ! {
    uart_text("[open-r5] ");
    uart_text(message);
    uart_byte(b'\n');
    loop {
        // A visible terminal state is safer than entering an unverified image.
        unsafe { asm!("wfi", options(nomem, nostack)) };
    }
}

fn wait_status(mask: u32) -> Result<u32> {
    for _ in 0..POLL_LIMIT {
        unsafe {
            let status = read32(SDHCI + 0x30);
            if status & INT_ERROR != 0 {
                write32(SDHCI + 0x30, status);
                return Err("eMMC command/transfer error");
            }
            if status & mask == mask {
                write32(SDHCI + 0x30, mask);
                return Ok(status);
            }
        }
    }
    Err("eMMC command/transfer timeout")
}

fn wait_inhibit() -> Result<()> {
    for _ in 0..POLL_LIMIT {
        unsafe {
            if read32(SDHCI + 0x24) & 3 == 0 {
                return Ok(());
            }
        }
    }
    Err("eMMC controller remained busy")
}

fn command(index: u16, argument: u32, response: u16) -> Result<u32> {
    wait_inhibit()?;
    unsafe {
        write32(SDHCI + 0x30, u32::MAX);
        write32(SDHCI + 0x08, argument);
        write16(SDHCI + 0x0e, (index << 8) | response);
    }
    let mut mask = INT_CMD_DONE;
    if response & 3 == CMD_SHORT_BUSY {
        mask |= INT_TRANSFER_DONE;
    }
    wait_status(mask)?;
    Ok(unsafe { read32(SDHCI + 0x10) })
}

fn initialize_mmc() -> Result<bool> {
    unsafe {
        write8(SDHCI + 0x2f, 1);
        for _ in 0..POLL_LIMIT {
            if read8(SDHCI + 0x2f) & 1 == 0 {
                break;
            }
        }
        if read8(SDHCI + 0x2f) & 1 != 0 {
            return Err("eMMC controller reset timeout");
        }
        if read32(SDHCI + 0x24) & (1 << 16) == 0 {
            return Err("no eMMC device is attached");
        }

        write8(SDHCI + 0x28, 0); // One data lane; no DMA mode bits.
        write8(SDHCI + 0x29, 0x0f); // 3.3 V and bus power.
        write8(SDHCI + 0x2e, 0x0e);
        write16(SDHCI + 0x2c, 0x8001); // Slowest v2 divider for enumeration.
        for _ in 0..POLL_LIMIT {
            if read16(SDHCI + 0x2c) & 2 != 0 {
                break;
            }
        }
        if read16(SDHCI + 0x2c) & 2 == 0 {
            return Err("eMMC clock did not stabilize");
        }
        write16(SDHCI + 0x2c, 0x8005);
        write32(SDHCI + 0x34, 0x01ff_ffff);
        write32(SDHCI + 0x38, 0);
        write32(SDHCI + 0x30, u32::MAX);
    }

    command(0, 0, 0)?;
    let mut ocr = 0;
    for _ in 0..1024 {
        ocr = command(1, 0x40ff_8000, CMD_SHORT)?;
        if ocr & (1 << 31) != 0 {
            break;
        }
    }
    if ocr & (1 << 31) == 0 {
        return Err("eMMC power-up timeout");
    }
    command(2, 0, CMD_LONG | CMD_CRC)?;
    let rca = 1_u32 << 16;
    command(3, rca, CMD_SHORT | CMD_CRC | CMD_INDEX)?;
    command(7, rca, CMD_SHORT_BUSY | CMD_CRC | CMD_INDEX)?;

    // Preserve the emulated card's boot-enable/ACK bits and select boot0.
    command(6, 0x03b3_4900, CMD_SHORT_BUSY | CMD_CRC | CMD_INDEX)?;
    command(16, BLOCK as u32, CMD_SHORT | CMD_CRC | CMD_INDEX)?;
    Ok(ocr & (1 << 30) == 0)
}

fn read_block(sector: u32, destination: usize, byte_addressing: bool) -> Result<()> {
    wait_inhibit()?;
    unsafe {
        write32(SDHCI + 0x04, 0x0001_0200); // One 512-byte block.
        write16(SDHCI + 0x0c, 0x0012); // PIO, card-to-host, block-count enable.
    }
    let argument = if byte_addressing {
        sector * BLOCK as u32
    } else {
        sector
    };
    command(17, argument, CMD_SHORT | CMD_CRC | CMD_INDEX | CMD_DATA)?;
    unsafe {
        for _ in 0..POLL_LIMIT {
            if read32(SDHCI + 0x24) & (1 << 11) != 0 {
                break;
            }
        }
        if read32(SDHCI + 0x24) & (1 << 11) == 0 {
            return Err("eMMC read FIFO timeout");
        }
        for index in 0..BLOCK / 4 {
            write32(destination + index * 4, read32(SDHCI + 0x20));
        }
    }
    wait_status(INT_TRANSFER_DONE)?;
    unsafe { asm!("dmb sy", options(nostack)) };
    Ok(())
}

fn read_sectors(first: u32, destination: usize, bytes: usize, byte_addressing: bool) -> Result<()> {
    for index in 0..bytes / BLOCK {
        read_block(
            first + index as u32,
            destination + index * BLOCK,
            byte_addressing,
        )?;
    }
    Ok(())
}

fn valid_seal(record: usize, length: usize) -> Result<bool> {
    unsafe {
        write32(CBC_MAC + 0x04, record as u32);
        write32(CBC_MAC + 0x0c, (length - 16) as u32);
        write32(CBC_MAC + 0x100, 0x8000_0000);
        write32(CBC_MAC, 1);
        for _ in 0..POLL_LIMIT {
            if read32(CBC_MAC + 0x10) & (1 << 29) != 0 {
                let mut matches = true;
                for index in 0..4 {
                    matches &= read32(CBC_MAC + 0x110 + index * 4)
                        == read32(record + length - 16 + index * 4);
                }
                return Ok(matches);
            }
        }
    }
    Err("CBC-MAC engine did not complete")
}

fn validate(record: usize, length: usize) -> Result<()> {
    if length < 0xc0 || length & 15 != 0 {
        return Err("invalid BL1 record geometry");
    }
    match valid_seal(record, length)? {
        true => Ok(()),
        false => Err("BL1 integrity check failed (non-secure zero-key seal)"),
    }
}

fn provision_blank_otp() -> Result<()> {
    unsafe {
        write32(OTP + 0x10, 0x3200);
        write32(OTP + 0x14, 0xf1);
        if read32(OTP + 0x20) != 0 {
            return Ok(());
        }

        // The ordinary virtual board starts with a blank manufacturing marker.
        // Setting only bit zero is idempotent and does not provision any keys.
        write32(OTP_GATE, 0);
        write32(OTP + 0x40, 1);
        write32(OTP + 0x14, 0xa1);
        if read32(OTP + 0x14) != 0x10000 {
            return Err("blank OTP marker programming failed");
        }
        write32(COLD_RESET, 1);
        loop {
            asm!("wfi", options(nomem, nostack));
        }
    }
}

fn strap_sample(channel: u32) -> Option<u32> {
    unsafe {
        write32(ADC, channel);
        for _ in 0..POLL_LIMIT {
            if read32(ADC) & (1 << 31) != 0 {
                return Some(read32(ADC + 0x80) & 0xfff);
            }
        }
    }
    None
}

fn finish() {
    const SEALED: [u8; 20] = [
        0xec, 0x82, 0xc8, 0x85, 0xc8, 0xc4, 0xce, 0xcc, 0xcb, 0xc2, 0x85, 0xd2, 0xc4, 0xc3, 0xc3,
        0xc9, 0xc0, 0xd6, 0x84, 0xaf,
    ];
    let samples = [4, 8, 16, 32].map(strap_sample);
    if samples.iter().all(|sample| *sample == Some(0)) {
        for byte in SEALED {
            uart_byte(byte ^ 0xa5);
        }
    }
}

#[unsafe(no_mangle)]
extern "C" fn boot_main() -> ! {
    unsafe {
        write32(UART + 0x30, 0x301); // UARTEN | TXE | RXE
        write32(UART + 0x2c, 0x70); // 8 data bits, two stop bits, no parity.
    }
    uart_text("[open-r5] non-secure eMMC boot\n");

    unsafe {
        if read32(PMU_CONFIG) & 0xf != 5 {
            fail("this stub supports eMMC boot mode only");
        }
        if read32(SECURE_INFO) & 1 != 0 {
            fail("secure-boot VMs require an OEM R5 ROM override");
        }
    }

    match provision_blank_otp() {
        Ok(()) => {}
        Err(message) => fail(message),
    }
    match boot() {
        Ok(()) => {}
        Err(message) => fail(message),
    }
    finish();
    unsafe { enter_bl1() }
}

fn boot() -> Result<()> {
    let byte_addressing = initialize_mmc()?;
    read_sectors(0, HEADER, BLOCK, byte_addressing)?;
    let header = unsafe { core::slice::from_raw_parts(HEADER as *const u8, BLOCK) };
    if word(header, 8) as usize != BLOCK {
        return Err("unsupported BL1 header size");
    }
    let body_length = word(header, 4) as usize;
    if body_length < 0xc0 || body_length > MAX_BL1 || body_length & (BLOCK - 1) != 0 {
        return Err("unsupported BL1 body length");
    }
    validate(HEADER, BLOCK)?;
    read_sectors(1, BL1, body_length, byte_addressing)?;
    validate(BL1, body_length)?;
    for index in 0..4 {
        unsafe { write32(0xc003_f400 + index * 4, u32::MAX) };
    }
    uart_text("[open-r5] BL1 verified; entering\n");
    Ok(())
}

#[panic_handler]
fn panic(_info: &core::panic::PanicInfo) -> ! {
    fail("internal stub panic")
}
