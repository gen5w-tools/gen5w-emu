use anyhow::{Result, bail};

#[derive(Clone, Copy, Default)]
struct Timer {
    load: u32,
    control: u32,
    flag: u32,
    deadline: Option<u64>,
}

impl Timer {
    fn period(&self) -> u64 {
        ((u64::from(self.load) + 1) * 10_000).div_ceil(64_001)
    }

    fn advance(&mut self, step: u64) {
        if let Some(deadline) = self.deadline.filter(|&end| step >= end) {
            self.flag = 1;
            let period = self.period();
            self.deadline = Some(deadline + ((step - deadline) / period + 1) * period);
        }
    }
}

#[derive(Clone, Default)]
pub struct Pit([Timer; 8]);

impl Pit {
    pub fn read(&mut self, offset: u32, step: u64) -> u32 {
        let timer = &mut self.0[(offset / 16) as usize];
        timer.advance(step);
        match offset % 16 {
            0 => timer.load,
            // Delay loops only need to observe an expired polled timer.
            4 | 12 if timer.control & 3 == 1 => {
                timer.flag = 1;
                u32::from(offset % 16 == 12)
            }
            4 => timer.deadline.map_or(timer.load, |end| {
                ((end - step) * 64_001 / 10_000).min(u64::from(u32::MAX)) as u32
            }),
            8 => timer.control,
            12 => timer.flag,
            _ => 0,
        }
    }

    pub fn write(&mut self, offset: u32, value: u32, step: u64) {
        let timer = &mut self.0[(offset / 16) as usize];
        timer.advance(step);
        match offset % 16 {
            0 => timer.load = value,
            8 => {
                if value & 1 == 0 {
                    timer.deadline = None;
                } else if timer.control & 1 == 0 {
                    timer.deadline = Some(step + timer.period());
                }
                timer.control = value;
            }
            12 => timer.flag &= !(value & 1),
            _ => {}
        }
    }

    pub fn pending(&mut self, step: u64, vectors: &[u8]) -> Option<u8> {
        self.0
            .iter_mut()
            .zip(vectors)
            .filter_map(|(timer, &vector)| {
                timer.advance(step);
                (timer.control & 3 == 3 && timer.flag != 0).then_some(vector)
            })
            .min()
    }
}

#[derive(Clone, Copy)]
enum I2cPeer {
    Registers,
    Amplifier(usize),
}

#[derive(Clone)]
pub struct I2c {
    regs: [u8; 6],
    memory: [u8; 256],
    pointer: u8,
    peer: Option<I2cPeer>,
    starting: bool,
    indexing: bool,
    amp_ib1: [u8; 2],
    amp_byte: usize,
}

impl Default for I2c {
    fn default() -> Self {
        Self {
            regs: [0; 6],
            memory: [0; 256],
            pointer: 0,
            peer: None,
            starting: false,
            indexing: false,
            amp_ib1: [0; 2],
            amp_byte: 0,
        }
    }
}

impl I2c {
    pub fn read(&mut self, offset: usize) -> u8 {
        let value = self.regs[offset];
        if offset == 4 && self.regs[2] & 0xb0 == 0x20 {
            self.regs[4] = match self.peer {
                Some(I2cPeer::Registers) => {
                    let byte = self.memory[self.pointer as usize];
                    self.pointer = self.pointer.wrapping_add(1);
                    byte
                }
                Some(I2cPeer::Amplifier(chip)) => {
                    // TDF854x: five diagnostic bytes. The virtual
                    // channels have normal loads and a stable supply.
                    let enabled = self.amp_ib1[chip] & 1;
                    let byte = match self.amp_byte {
                        1 => (1 ^ enabled) << 7, // DB2: POR / disabled.
                        4 => enabled,            // DB5: output stage active.
                        0 | 2 | 3 => 0,
                        _ => 0xff,
                    };
                    self.amp_byte = (self.amp_byte + 1).min(5);
                    byte
                }
                None => 0xff,
            };
            // Reading IBDR clocks the next byte. RXAK samples SDA on its
            // ninth clock, including the master's final NACK (TXAK).
            let nack = self.regs[2] & 8 != 0;
            self.regs[3] = (self.regs[3] & !1) | 0x82 | u8::from(nack);
            if nack {
                // The slave releases SDA. The master can still clock
                // another byte until software issues STOP.
                self.peer = None;
            }
        }
        value
    }

    pub fn write(&mut self, offset: usize, value: u8) {
        let previous = self.regs[offset];
        if offset == 3 {
            self.regs[3] &= !(value & 0x12);
            return;
        }
        self.regs[offset] = value;
        match offset {
            2 if value & 0x80 != 0 => {
                self.regs[3] = 0;
                self.regs[2] &= !0x20;
                self.starting = false;
                self.peer = None;
            }
            2 if previous & 0x80 == 0 && value & 0x20 != 0 => {
                self.starting |= previous & 0x20 == 0 || value & 4 != 0;
                self.regs[3] |= 0x20;
                self.regs[2] &= !4;
            }
            2 if previous & 0x80 == 0 => {
                self.regs[3] &= !0x20;
                self.peer = None;
            }
            4 if self.regs[2] & 0x30 == 0x30 => {
                if self.starting {
                    self.starting = false;
                    self.peer = match value >> 1 {
                        0x33 => Some(I2cPeer::Registers),
                        // ADSEL values and observed amplifier transactions.
                        0x6a => Some(I2cPeer::Amplifier(0)),
                        0x6f => Some(I2cPeer::Amplifier(1)),
                        _ => None,
                    };
                    self.amp_byte = 0;
                    self.indexing = value & 1 == 0;
                    self.regs[3] = (self.regs[3] & !1) | u8::from(self.peer.is_none());
                } else {
                    match self.peer {
                        Some(I2cPeer::Registers) if self.indexing => {
                            self.pointer = value;
                            self.indexing = false;
                        }
                        Some(I2cPeer::Registers) => {
                            self.memory[self.pointer as usize] = value;
                            self.pointer = self.pointer.wrapping_add(1);
                        }
                        Some(I2cPeer::Amplifier(chip)) => {
                            // Firmware sends the five-byte TDF8546 instruction
                            // sequence. IB1 controls the status modeled above.
                            if self.amp_byte < 5 {
                                if self.amp_byte == 0 {
                                    self.amp_ib1[chip] = value;
                                }
                                self.amp_byte += 1;
                            } else {
                                self.regs[3] |= 1;
                            }
                        }
                        None => {}
                    }
                }
                self.regs[3] |= 0x82;
            }
            _ => {}
        }
    }

    pub fn pending(&self) -> bool {
        self.regs[2] & 0x40 != 0 && self.regs[3] & 2 != 0
    }
}

#[derive(Clone)]
pub struct SpiMemory {
    bytes: Box<[u8]>,
    command: Option<u8>,
    address: u16,
    address_bytes: usize,
    status: u8,
    sleeping: bool,
}

impl SpiMemory {
    pub fn new(bytes: Box<[u8]>) -> Self {
        assert!(!bytes.is_empty(), "SPI memory must not be empty");
        Self {
            bytes,
            command: None,
            address: 0,
            address_bytes: 0,
            status: 0,
            sleeping: false,
        }
    }

    pub fn retain_cells(&mut self, live: &Self) {
        self.bytes.copy_from_slice(&live.bytes);
    }

    /// Next cell address the current (possibly multi-call) frame will touch.
    pub fn addr(&self) -> u16 {
        self.address
    }

    pub fn transfer(&mut self, data: &mut [u8], release: bool) -> Result<()> {
        for byte in data {
            let input = *byte;
            *byte = 0;
            if self.sleeping && self.command != Some(0xab) && input != 0xab {
                self.command = Some(0xb9);
                *byte = 0xff;
                continue;
            }
            match self.command {
                None => self.command = Some(input),
                Some(2 | 3) if self.address_bytes < 2 => {
                    self.address = (self.address << 8) | u16::from(input);
                    self.address_bytes += 1;
                }
                Some(2 | 3) => {
                    let index = self.address as usize % self.bytes.len();
                    if self.command == Some(3) {
                        *byte = self.bytes[index];
                    } else if self.status & 2 != 0 {
                        self.bytes[index] = input;
                    }
                    self.address = self.address.wrapping_add(1);
                }
                Some(1) if self.status & 2 != 0 => self.status = (input & 0xfc) | 2,
                Some(5) => *byte = self.status,
                Some(1 | 4 | 6 | 0xab | 0xb9) => {}
                Some(command) => bail!("unsupported SPI memory command {command:#x}"),
            }
        }
        if release {
            match self.command.take() {
                Some(6) => self.status |= 2,
                Some(1 | 2 | 4) => self.status &= !2,
                Some(0xab) => self.sleeping = false,
                Some(0xb9) => self.sleeping = true,
                _ => {}
            }
            self.address_bytes = 0;
            self.address = 0;
        }
        Ok(())
    }
}

#[derive(Clone)]
pub struct SpiPeer {
    bytes: [u8; 256],
    selector: u8,
    cursor: usize,
}

impl Default for SpiPeer {
    fn default() -> Self {
        Self {
            bytes: [0; 256],
            selector: 0,
            cursor: 0,
        }
    }
}

impl SpiPeer {
    pub fn request(&mut self, data: &[u8]) -> Result<()> {
        if data.len() < 2 || usize::from(data[0]) != data.len() {
            bail!("unsupported board SPI request framing");
        }
        self.selector = data[1];
        self.cursor = 0;
        for (offset, &byte) in data[2..].iter().enumerate() {
            self.bytes[self.selector.wrapping_add(offset as u8) as usize] = byte;
        }
        Ok(())
    }

    pub fn receive(&mut self, data: &mut [u8]) {
        for byte in data {
            *byte = if self.cursor == 0 {
                0
            } else {
                self.bytes[self.selector.wrapping_add((self.cursor - 1) as u8) as usize]
            };
            self.cursor += 1;
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn i2c_receive_reports_the_acknowledge_clock_and_keeps_the_latched_byte() {
        let mut bus = I2c::default();
        bus.write(2, 0x70);
        for byte in [0x66, 0x20, 0x42, 0x53] {
            bus.write(4, byte);
            assert!(bus.pending());
            assert_eq!(bus.read(3) & 1, 0);
            bus.write(3, 0x12);
        }
        bus.write(2, 0x50);

        bus.write(2, 0x70);
        bus.write(4, 0x66);
        bus.write(3, 0x12);
        bus.write(4, 0x20);
        bus.write(3, 0x12);
        bus.write(2, 0x74);
        bus.write(4, 0x67);
        bus.write(3, 0x12);
        bus.write(2, 0x60);
        bus.read(4); // Dummy read starts the first byte, with ACK.
        assert!(bus.pending());
        assert_eq!(bus.read(3) & 1, 0);
        bus.write(3, 0x12);
        bus.write(2, 0x68);
        assert_eq!(bus.read(4), 0x42);
        assert!(bus.pending());
        assert_eq!(bus.read(3) & 1, 1);
        bus.write(3, 0x12);
        assert_eq!(bus.read(4), 0x53);
        assert!(bus.pending()); // The controller clocks an idle byte.
        bus.write(3, 0x12);
        bus.write(2, 0x50);
        assert_eq!(bus.read(4), 0xff);
        assert!(!bus.pending());
    }

    #[test]
    fn i2c_amplifiers_keep_separate_start_state_and_return_status() {
        let mut bus = I2c::default();
        bus.write(2, 0x70);
        for byte in [0xde, 0xfb, 0xf6, 0, 0, 0xd0] {
            bus.write(4, byte);
            assert_eq!(bus.read(3) & 1, 0);
            bus.write(3, 0x12);
        }
        bus.write(2, 0x50);

        for (address, expected) in [(0xdf, [0, 0, 0, 0, 1]), (0xd5, [0, 0x80, 0, 0, 0])] {
            bus.write(2, 0x70);
            bus.write(4, address);
            assert_eq!(bus.read(3) & 1, 0);
            bus.write(3, 0x12);
            bus.write(2, 0x60);
            bus.read(4);
            for byte in &expected[..3] {
                bus.write(3, 0x12);
                assert_eq!(bus.read(4), *byte);
            }
            bus.write(3, 0x12);
            bus.write(2, 0x68);
            assert_eq!(bus.read(4), expected[3]);
            assert_eq!(bus.read(3) & 1, 1);
            bus.write(2, 0x50);
            assert_eq!(bus.read(4), expected[4]);
        }

        bus.write(2, 0x70);
        bus.write(4, 0x40);
        assert_eq!(bus.read(3) & 1, 1);
    }

    fn memory() -> SpiMemory {
        SpiMemory::new(vec![0; 0x8000].into_boxed_slice())
    }

    fn transfer(memory: &mut SpiMemory, data: &mut [u8], release: bool) {
        memory.transfer(data, release).unwrap();
    }

    #[test]
    fn split_read_returns_mirror_payload() {
        let mut memory = memory();
        transfer(&mut memory, &mut [0x03, 0x01], false);
        transfer(&mut memory, &mut [0xa2], false);
        let mut payload = [0; 2];
        transfer(&mut memory, &mut payload, true);
        assert_eq!(payload, [0, 0]);

        transfer(&mut memory, &mut [0x06], true);
        transfer(&mut memory, &mut [0x02, 0x01, 0xa2], false);
        transfer(&mut memory, &mut [0x01, 0x02], true);
        transfer(&mut memory, &mut [0x03, 0x01, 0xa2], false);
        let mut payload = [0; 2];
        transfer(&mut memory, &mut payload, true);
        assert_eq!(payload, [0x01, 0x02]);
    }

    #[test]
    fn writes_require_enable_and_address_wraps_at_device_size() {
        let mut memory = memory();
        transfer(&mut memory, &mut [0x02, 0x7f, 0xff], false);
        transfer(&mut memory, &mut [0xaa, 0xbb], true);
        transfer(&mut memory, &mut [0x03, 0x00, 0x00], false);
        let mut payload = [0; 1];
        transfer(&mut memory, &mut payload, true);
        assert_eq!(payload, [0]);

        transfer(&mut memory, &mut [0x06], true);
        transfer(&mut memory, &mut [0x02, 0x7f, 0xff], false);
        transfer(&mut memory, &mut [0xaa, 0xbb], true);
        transfer(&mut memory, &mut [0x03, 0x7f, 0xff], false);
        let mut payload = [0; 2];
        transfer(&mut memory, &mut payload, true);
        assert_eq!(payload, [0xaa, 0xbb]);
    }

    #[test]
    fn write_enable_is_visible_and_cleared_after_write() {
        let mut memory = memory();
        transfer(&mut memory, &mut [0x06], true);
        let mut status = [0];
        transfer(&mut memory, &mut [0x05], false);
        transfer(&mut memory, &mut status, true);
        assert_eq!(status, [2]);

        transfer(&mut memory, &mut [0x02, 0x00, 0x00], false);
        transfer(&mut memory, &mut [0x55], true);
        transfer(&mut memory, &mut [0x05], false);
        transfer(&mut memory, &mut status, true);
        assert_eq!(status, [0]);
    }
}
