use crate::{
    RAM_BASE, RAM_SIZE,
    can::Can,
    cpu,
    devices::{I2c, Pit, SpiMemory, SpiPeer},
    nvm,
};
use anyhow::{Context, Result, bail, ensure};
use icicle_vm::cpu::{
    Cpu,
    mem::{IoMemory, MemResult, perm},
};
use std::{
    cell::RefCell,
    collections::{BTreeMap, BTreeSet, HashMap, VecDeque},
    rc::Rc,
};

const PIT: u32 = 0xc3ff0100;
const I2C: u32 = 0xffe30000;
const INTC: u32 = 0xfff48000;
const DSPI4: u32 = 0xfffa0000;
const DSPI_MCR: u32 = DSPI4;
const DSPI_SR: u32 = DSPI4 + 0x2c;
const DSPI_RSER: u32 = DSPI4 + 0x30;
const DSPI_PUSHR: u32 = DSPI4 + 0x34;
const DSPI_POPR: u32 = DSPI4 + 0x38;
const DSPI_DIS_RXF: u32 = 0x0000_1000;
const DSPI_ROOE: u32 = 0x0100_0000;
const DMA: u32 = 0xfff44000;
const DMA_ERQ: u32 = DMA + 0x0c;
const DMA_SERQ: u32 = DMA + 0x18;
const DMA_CERQ: u32 = DMA + 0x19;
const DMA_CIRQ: u32 = DMA + 0x1c;
const DMA_SSBR: u32 = DMA + 0x1e;
const DMA_INT: u32 = DMA + 0x24;
const DMA_TCD: u32 = 0xfff45000;
const DMAMUX: u32 = 0xfffdc000;
const DSPI_FIFO_DEPTH: usize = 4;
const GPIO_BANKS: [(u32, usize, usize, usize); 2] =
    [(0xc3f90000, 0x178, 24, 0), (0xc3f94000, 0x232, 27, 2)];
// LINFlex1 receive/transmit vectors, RX DMA channel and clock.
const UART1_CONFIG_RECORD: [u8; 16] = [0x26, 0x27, 0, 0, 0, 0x22, 0, 0x0c, 0, 0, 0, 2, 0, 0, 0, 1];

// Shared driver ABI. OEM images relocate the code and its board tables as
// applications change. Resolve the modeled driver boundaries from their code
// and table layouts, independently of the image's model, release and hash.
#[derive(Clone, Copy)]
pub struct DriverLayout {
    pub transfers: [Option<u64>; 4],
    tables: Option<usize>,
    uart1_config: Option<u32>,
}

impl DriverLayout {
    fn locate(flash: &[u8]) -> Self {
        fn unique(flash: &[u8], pattern: &[u8]) -> Option<usize> {
            let mut matches = flash
                .windows(pattern.len())
                .step_by(2)
                .enumerate()
                .filter_map(|(index, window)| (window == pattern).then_some(index * 2));
            matches.next().filter(|_| matches.next().is_none())
        }

        // UART TX starts with the same prologue, followed by a load from a
        // relocated global. Match the instructions around its displacement.
        let uart = hex::decode("182106e80080d3d1d4e1d5f1d7017188e001518c").unwrap();
        let uart_tail = hex::decode("71400000500c000855410008013e014f015d").unwrap();
        let mut uart_matches = flash
            .windows(uart.len() + 2 + uart_tail.len())
            .step_by(2)
            .enumerate()
            .filter_map(|(index, window)| {
                (window.starts_with(&uart) && window.ends_with(&uart_tail))
                    .then_some((index * 2) as u64)
            });
        let uart = uart_matches
            .next()
            .filter(|_| uart_matches.next().is_none());

        let spi = [
            "18210698008019c109205401006c013f024f0158d36102760309031e71e00000",
            "182106b800801a4109105401004c013b024e015f026a027c7d15437803194808",
            "182106a8008019e109145401005c013b024a015f0269027b03087d304b785b21",
        ]
        .map(|pattern| unique(flash, &hex::decode(pattern).unwrap()).map(|address| address as u64));

        let pit_vectors = hex::decode("3b3c3d7f80818283000102000304050607").unwrap();
        let tables = unique(flash, &pit_vectors).filter(|&base| base + 0x232 + 27 <= flash.len());
        let uart1_config = unique(flash, &UART1_CONFIG_RECORD).map(|address| address as u32);
        Self {
            transfers: [uart, spi[0], spi[1], spi[2]],
            tables,
            uart1_config,
        }
    }
}

const UART_RX_DESC_OFFSET: u64 = 0x40;

#[derive(Clone)]
struct DmaJob {
    channel: u8,
    software: bool,
    source: u32,
    source_offset: i16,
    source_size: usize,
    destination: u32,
    destination_offset: i16,
    destination_size: usize,
    nbytes: usize,
    iterations: u16,
    biter: u16,
    csr: u16,
}

#[derive(Clone)]
pub struct Board {
    flash: Box<[u8]>,
    pub drivers: DriverLayout,
    regs: HashMap<u32, u8>,
    pins: [u8; 256],
    adc: u16,
    pub step: u64,
    active_irq: Option<u8>,
    software_irq: bool,
    gpio_irq: Option<Option<u8>>,
    pit: Pit,
    i2c: I2c,
    pub can: Can,
    pub switches: u32,
    spi_memory: SpiMemory,
    spi_rx: VecDeque<u8>,
    spi_rx_shift: Option<u8>,
    spi_peer: SpiPeer,
    dma_software: u32,
    dma_enable: u32,
    dma_jobs: BTreeMap<u8, DmaJob>,
    peripheral_irqs: BTreeSet<u8>,
    device_error: Option<String>,
}

pub struct UartTx {
    pub channel: u8,
    pub bytes: Vec<u8>,
}

impl Board {
    // Restore peripheral state without rewinding external inputs or SPI cells.
    pub fn reset_from(&mut self, ready: &Self) {
        let mut fresh = ready.clone();
        fresh.spi_memory.retain_cells(&self.spi_memory);
        fresh.switches = self.switches;
        fresh.can.pending = std::mem::take(&mut self.can.pending);
        fresh.can.replies = std::mem::take(&mut self.can.replies);
        fresh.can.received = self.can.received;
        *self = fresh;
    }

    pub fn new(flash: Vec<u8>, adc: u16, nvm: nvm::Config) -> Self {
        let mut pins = [0; 256];
        pins[1] = 1;
        pins[2] = 1;
        // Firmware debounces this input and reports 0x6500 when it is held low.
        pins[24] = 1;
        pins[91] = 1;
        Self {
            drivers: DriverLayout::locate(&flash),
            flash: flash.into_boxed_slice(),
            regs: HashMap::new(),
            pins,
            adc,
            step: 0,
            active_irq: None,
            software_irq: false,
            gpio_irq: None,
            pit: Pit::default(),
            i2c: I2c::default(),
            can: Can::default(),
            switches: 33298432,
            spi_memory: SpiMemory::new(nvm.image()),
            spi_rx: VecDeque::new(),
            spi_rx_shift: None,
            spi_peer: SpiPeer::default(),
            dma_software: 0,
            dma_enable: 0,
            dma_jobs: BTreeMap::new(),
            peripheral_irqs: BTreeSet::new(),
            device_error: None,
        }
    }

    pub fn flash(&self) -> &[u8] {
        &self.flash
    }

    fn stored_word(&self, addr: u32) -> u32 {
        u32::from_be_bytes(std::array::from_fn(|i| {
            self.regs.get(&(addr + i as u32)).copied().unwrap_or(0)
        }))
    }

    fn store(&mut self, addr: u32, data: &[u8]) {
        for (i, &byte) in data.iter().enumerate() {
            self.regs.insert(addr + i as u32, byte);
        }
    }

    pub fn set_pin(&mut self, pin: u8, level: u8) {
        if std::mem::replace(&mut self.pins[pin as usize], level) == level {
            return;
        }
        self.gpio_irq = None;
        let Some(tables) = self.drivers.tables else {
            return;
        };
        for (base, offset, count, first) in GPIO_BANKS {
            let start = tables + offset;
            // The inverse table in the firmware driver uses the last matching index.
            if let Some(index) = self.flash[start..start + count]
                .iter()
                .rposition(|&item| item == pin)
            {
                let bit = 1 << (first + index);
                let edge = base + if level != 0 { 0x28 } else { 0x2c };
                if self.stored_word(edge) & bit != 0 {
                    let flags = self.stored_word(base + 0x14) | bit;
                    self.store(base + 0x14, &flags.to_be_bytes());
                }
            }
        }
    }

    pub fn interrupt(&mut self) -> Option<u8> {
        if self.active_irq.is_some() || self.regs.get(&(INTC + 0x0b)).copied().unwrap_or(0) != 0 {
            return None;
        }
        let gpio = if let Some(cached) = self.gpio_irq {
            cached
        } else {
            let irq = GPIO_BANKS
                .iter()
                .zip([41, 46])
                .filter_map(|(&(base, ..), first)| {
                    let flags = self.stored_word(base + 0x14) & self.stored_word(base + 0x18);
                    (flags != 0).then(|| first + flags.trailing_zeros() as u8 / 8)
                })
                .min();
            self.gpio_irq = Some(irq);
            irq
        };
        let (pit, i2c, can) = self.drivers.tables.map_or((None, None, None), |base| {
            (
                self.pit.pending(self.step, &self.flash[base..][..8]),
                self.i2c.pending().then_some(self.flash[base + 0xfc]),
                self.can.interrupt(&self.flash[base + 0x128..][..48]),
            )
        });
        let vector = [
            self.software_irq.then_some(1),
            pit,
            i2c,
            can,
            gpio,
            self.peripheral_irqs.iter().copied().min(),
        ]
        .into_iter()
        .flatten()
        .min()?;
        self.active_irq = Some(vector);
        Some(vector)
    }

    pub fn uart1_slot(&self, cpu: &mut Cpu) -> Result<Option<u64>> {
        let Some(config) = self.drivers.uart1_config else {
            return Ok(None);
        };
        let config = config.to_be_bytes();
        let mut ram = vec![0; RAM_SIZE as usize];
        cpu.mem.read_bytes(RAM_BASE, &mut ram, perm::NONE)?;
        // The initialized RX channel keeps its flash configuration pointer
        // and its descriptor pointer in parallel driver arrays in SRAM.
        let mut slots = ram
            .windows(UART_RX_DESC_OFFSET as usize + 4)
            .step_by(4)
            .enumerate()
            .filter_map(|(index, fields)| {
                let desc = u64::from(u32::from_be_bytes(
                    fields[UART_RX_DESC_OFFSET as usize..].try_into().unwrap(),
                ));
                let valid = fields.starts_with(&config)
                    && desc.is_multiple_of(4)
                    && (RAM_BASE..=RAM_BASE + RAM_SIZE - 14).contains(&desc);
                valid.then_some(RAM_BASE + index as u64 * 4)
            });
        Ok(slots.next().filter(|_| slots.next().is_none()))
    }

    pub fn uart_receive(cpu: &mut Cpu, slot: u64, queue: &mut VecDeque<u8>) -> Result<Vec<u8>> {
        if queue.is_empty() {
            return Ok(vec![]);
        }
        let config = u64::from(word(cpu, slot)?);
        let desc = u64::from(word(cpu, slot + UART_RX_DESC_OFFSET)?);
        if config == 0 || desc == 0 {
            return Ok(vec![]);
        }
        let capacity = half(cpu, config + 0x1e)?;
        let available = half(cpu, desc + 12)?;
        let count = queue.len().min(capacity.saturating_sub(available) as usize);
        if count == 0 {
            return Ok(vec![]);
        }

        let base = u64::from(word(cpu, desc)?);
        let cursor = half(cpu, desc + 10)?;
        ensure!(cursor < capacity, "UART RX cursor exceeds the ring");
        let bytes: Vec<_> = queue.drain(..count).collect();
        let tail = bytes.len().min(usize::from(capacity - cursor));
        cpu.mem
            .write_bytes(base + u64::from(cursor), &bytes[..tail], perm::WRITE)?;
        if tail < bytes.len() {
            cpu.mem.write_bytes(base, &bytes[tail..], perm::WRITE)?;
        }
        let cursor = ((usize::from(cursor) + count) % usize::from(capacity)) as u16;
        cpu.mem
            .write_bytes(desc + 10, &cursor.to_be_bytes(), perm::WRITE)?;
        cpu.mem.write_bytes(
            desc + 12,
            &(available + count as u16).to_be_bytes(),
            perm::WRITE,
        )?;
        cpu.mem
            .write_bytes(desc + 4, &1u32.to_be_bytes(), perm::WRITE)?;
        if word(cpu, config + 12)? == 2 {
            let dma_destination = (base as u32).wrapping_add(u32::from(cursor));
            cpu.mem
                .write_bytes(0xfff45070, &dma_destination.to_be_bytes(), perm::WRITE)?;
        }
        Ok(bytes)
    }

    pub fn transfer(&mut self, cpu: &mut Cpu) -> Result<(bool, Option<UartTx>)> {
        let pc = cpu.read_pc();
        let unit = cpu::read(cpu, "r3");
        let channel = cpu::read(cpu, "r4");
        let mut tx = None;
        let [uart, spi_tx, spi_rx, spi_switch] = self.drivers.transfers;
        match Some(pc) {
            entry if entry == uart => {
                let count = cpu::read(cpu, "r5");
                ensure!(unit <= 7 && count <= 65536, "invalid UART transfer");
                tx = Some(UartTx {
                    channel: unit as u8,
                    bytes: read_buffer(cpu, channel, count)?,
                });
            }
            entry if entry == spi_switch && unit == 0 && channel == 0 => {
                let stack = cpu::read(cpu, "r1");
                let destination = cpu::read(cpu, "r9");
                ensure!(
                    cpu::read(cpu, "r8") == 0
                        && cpu::read(cpu, "r10") == 0
                        && word(cpu, stack + 8)? == 4,
                    "unsupported switch monitor SPI format"
                );
                let inputs = self.switches | (1 ^ (self.switches.count_ones() & 1));
                cpu.mem
                    .write_bytes(destination, &inputs.to_be_bytes(), perm::WRITE)?;
            }
            entry if (entry == spi_tx || entry == spi_rx) && unit == 1 && channel == 0 => {
                let buffer = cpu::read(cpu, "r7");
                let count = cpu::read(cpu, "r9");
                ensure!(
                    cpu::read(cpu, "r8") == 0 && count <= 65536,
                    "unsupported SPI transfer"
                );
                let receive = entry == spi_rx;
                let mut data = if receive {
                    vec![0; count as usize]
                } else {
                    read_buffer(cpu, buffer, count)?
                };
                if receive {
                    self.spi_peer.receive(&mut data);
                    cpu.mem.write_bytes(buffer, &data, perm::WRITE)?;
                } else {
                    self.spi_peer.request(&data)?;
                }
            }
            _ => return Ok((false, None)),
        }
        cpu::write(cpu, "r3", 0);
        let next = cpu::read(cpu, "LR") & !1;
        cpu.write_pc(next);
        cpu.icount += 1;
        Ok((true, tx))
    }

    fn update_dspi_irqs(&mut self) {
        let status = self.stored_word(DSPI_SR);
        let enable = self.stored_word(DSPI_RSER);
        for (flag, required, dma_select, vector) in [
            (0x8000_0000, 0x8000_0000, 0, 214),           // TCF
            (0x1000_0000, 0x1000_0000, 0, 212),           // EOQF
            (0x0008_0000, 0x0008_0000, 0, 211),           // RFOF
            (0x0002_0000, 0x0002_0000, 0x0001_0000, 215), // RFDF interrupt, not DMA
            (0x0200_0000, 0x0200_0000, 0x0100_0000, 213), // TFFF interrupt, not DMA
        ] {
            if status & flag != 0 && enable & required == required && enable & dma_select == 0 {
                self.peripheral_irqs.insert(vector);
            } else {
                self.peripheral_irqs.remove(&vector);
            }
        }
    }

    fn update_dspi_status(&mut self) {
        let mut status = self.stored_word(DSPI_SR) & !(0x0002_0000 | 0x0200_0000);
        if !self.spi_rx.is_empty() {
            status |= 0x0002_0000;
        }
        // Transfers complete immediately in this model, so the TX side is
        // always ready. RX backpressure is handled independently by DMA pacing.
        status |= 0x0200_0000;
        self.store(DSPI_SR, &status.to_be_bytes());
        self.update_dspi_irqs();
    }

    fn dspi_push(&mut self, value: u32) -> Result<()> {
        self.store(DSPI_PUSHR, &value.to_be_bytes());
        let address = self.spi_memory.addr();
        if std::env::var("MICOM_TRACE_SPI").is_ok() {
            eprintln!(
                "spi-mem pushr addr={address:#06x} value={value:#010x} step={}",
                self.step
            );
        }
        let mut reply = [value as u8];
        if (value >> 16) & 0x3f == 1 {
            self.spi_memory
                .transfer(&mut reply, value & 0x8000_0000 == 0)?;
            let mcr = self.stored_word(DSPI_MCR);
            let depth = if mcr & DSPI_DIS_RXF != 0 {
                1
            } else {
                DSPI_FIFO_DEPTH
            };
            if self.spi_rx.len() < depth {
                self.spi_rx.push_back(reply[0]);
            } else {
                let status = self.stored_word(DSPI_SR) | 0x0008_0000;
                self.store(DSPI_SR, &status.to_be_bytes());
                if mcr & DSPI_ROOE != 0 {
                    self.spi_rx_shift = Some(reply[0]);
                }
            }
        }
        let mut status = self.stored_word(DSPI_SR) | 0x8000_0000;
        if value & 0x0800_0000 != 0 {
            status |= 0x1000_0000;
        }
        self.store(DSPI_SR, &status.to_be_bytes());
        self.update_dspi_status();
        Ok(())
    }

    fn dspi_pop(&mut self) -> u32 {
        let byte = self.spi_rx.pop_front().unwrap_or(0);
        if let Some(next) = self.spi_rx_shift.take() {
            self.spi_rx.push_back(next);
        }
        self.update_dspi_status();
        if std::env::var("MICOM_TRACE_SPI").is_ok() {
            eprintln!("spi-mem read reply={byte:#04x} step={}", self.step);
        }
        u32::from(byte)
    }

    fn set_dma_enable(&mut self, mask: u32) {
        self.dma_enable = mask & 0xffff;
        self.store(DMA_ERQ, &self.dma_enable.to_be_bytes());
    }

    fn clear_dma_interrupts(&mut self, mask: u32) {
        let pending = self.stored_word(DMA_INT) & !mask;
        self.store(DMA_INT, &pending.to_be_bytes());
        for channel in 0..16 {
            if mask & (1 << channel) != 0 {
                self.peripheral_irqs.remove(&(11 + channel));
            }
        }
    }

    fn decode_dma_job(&self, channel: u8, software: bool) -> Result<Option<DmaJob>> {
        let tcd = DMA_TCD + 0x20 * u32::from(channel);
        let citer = self.stored_word(tcd + 0x14);
        let biter_csr = self.stored_word(tcd + 0x1c);
        ensure!(
            citer & 0x8000_0000 == 0 && biter_csr & 0x8000_0000 == 0,
            "eDMA channel linking is unsupported on channel {channel}"
        );
        let csr = biter_csr as u16 & !0x80;
        ensure!(
            csr & 0x10 == 0,
            "eDMA scatter-gather is unsupported on channel {channel}"
        );
        let iterations = (citer >> 16) as u16;
        if iterations == 0 {
            return Ok(None);
        }
        let attributes = (self.stored_word(tcd + 4) >> 16) as u16;
        let source_size = 1 << ((attributes >> 8) & 7);
        let destination_size = 1 << (attributes & 7);
        let nbytes = self.stored_word(tcd + 8) as usize;
        ensure!(
            matches!(source_size, 1 | 2 | 4)
                && matches!(destination_size, 1 | 2 | 4)
                && nbytes != 0
                && nbytes.is_multiple_of(source_size)
                && nbytes.is_multiple_of(destination_size)
                && nbytes
                    .checked_mul(usize::from(iterations))
                    .is_some_and(|n| n <= 16 * 1024 * 1024),
            "unsupported eDMA transfer on channel {channel}"
        );
        Ok(Some(DmaJob {
            channel,
            software,
            source: self.stored_word(tcd),
            source_offset: self.stored_word(tcd + 4) as u16 as i16,
            source_size,
            destination: self.stored_word(tcd + 0x10),
            destination_offset: self.stored_word(tcd + 0x14) as u16 as i16,
            destination_size,
            nbytes,
            iterations,
            biter: (biter_csr >> 16) as u16,
            csr,
        }))
    }

    fn insert_dma_job(&mut self, job: DmaJob) -> Result<()> {
        ensure!(
            !self.dma_jobs.contains_key(&job.channel),
            "eDMA channel {} restarted while active",
            job.channel
        );
        let tcd = DMA_TCD + 0x20 * u32::from(job.channel);
        let biter_csr = self.stored_word(tcd + 0x1c) & !0x80;
        self.store(tcd + 0x1c, &biter_csr.to_be_bytes());
        self.dma_jobs.insert(job.channel, job);
        Ok(())
    }

    fn dma_ready(&self, job: &DmaJob) -> bool {
        // An RX overrun does not stop the DSPI master clock or empty TX FIFO.
        if job.source == DSPI_POPR && self.spi_rx.is_empty() {
            return false;
        }
        if job.software {
            return true;
        }
        if self.dma_enable & (1 << job.channel) == 0 {
            return false;
        }
        let mux = self
            .regs
            .get(&(DMAMUX + u32::from(job.channel)))
            .copied()
            .unwrap_or(0);
        if mux & 0xc0 != 0x80 {
            return false;
        }
        let enable = self.stored_word(DSPI_RSER);
        match (job.source == DSPI_POPR, job.destination == DSPI_PUSHR) {
            (true, false) => mux & 0x3f == 10 && enable & 0x0003_0000 == 0x0003_0000,
            (false, true) => mux & 0x3f == 9 && enable & 0x0300_0000 == 0x0300_0000,
            _ => false,
        }
    }

    fn dma_progress(&mut self, job: &DmaJob) {
        let tcd = DMA_TCD + 0x20 * u32::from(job.channel);
        self.store(tcd, &job.source.to_be_bytes());
        self.store(tcd + 0x10, &job.destination.to_be_bytes());
        let citer = (u32::from(job.iterations) << 16) | u32::from(job.destination_offset as u16);
        self.store(tcd + 0x14, &citer.to_be_bytes());
    }

    fn dma_done(&mut self, job: &DmaJob) {
        let tcd = DMA_TCD + 0x20 * u32::from(job.channel);
        let source = job
            .source
            .wrapping_add(self.stored_word(tcd + 0x0c) as i32 as u32);
        let destination = job
            .destination
            .wrapping_add(self.stored_word(tcd + 0x18) as i32 as u32);
        self.store(tcd, &source.to_be_bytes());
        self.store(tcd + 0x10, &destination.to_be_bytes());
        let citer = (u32::from(job.biter) << 16) | u32::from(job.destination_offset as u16);
        self.store(tcd + 0x14, &citer.to_be_bytes());
        let biter_csr = (u32::from(job.biter) << 16) | u32::from(job.csr | 0x80);
        self.store(tcd + 0x1c, &biter_csr.to_be_bytes());
        if job.csr & 0x08 != 0 {
            self.set_dma_enable(self.dma_enable & !(1 << job.channel));
        }
        if job.csr & 0x02 != 0 {
            let interrupts = self.stored_word(DMA_INT) | (1 << job.channel);
            self.store(DMA_INT, &interrupts.to_be_bytes());
            self.peripheral_irqs.insert(11 + job.channel);
        }
    }

    #[cfg(test)]
    fn dma_idle(&self) -> bool {
        self.dma_software == 0 && self.dma_jobs.is_empty()
    }

    fn check_devices(&self) -> Result<()> {
        if let Some(error) = &self.device_error {
            bail!(error.clone());
        }
        Ok(())
    }

    fn read_mmio(&mut self, addr: u32, data: &mut [u8]) {
        if let Some((unit, offset)) = Can::locate(addr, data.len()) {
            self.can.read(unit, offset, data);
            return;
        }
        match (addr, data.len()) {
            (I2C..=0xffe30005, 1) => data[0] = self.i2c.read((addr - I2C) as usize),
            (DSPI_POPR, 4) => data.copy_from_slice(&self.dspi_pop().to_be_bytes()),
            (PIT..=0xc3ff017f, 4) => {
                data.copy_from_slice(&self.pit.read(addr - PIT, self.step).to_be_bytes())
            }
            (0xc3fdc000, 4) => data.copy_from_slice(&0x44u32.to_be_bytes()), // MC_ME RUN0, oscillator ready.
            (0xc3f88000, 4) => data.copy_from_slice(&0x400u32.to_be_bytes()), // PLL locked.
            (0xc3f90800..=0xc3f908ff, 1) => data[0] = self.pins[(addr & 0xff) as usize],
            (0xffe00100..=0xffe0015f, 4) => {
                data.copy_from_slice(&(0x80000u32 | u32::from(self.adc)).to_be_bytes())
            }
            (0xfff48020..=0xfff48027, len)
                if addr as u64 + len as u64 <= u64::from(INTC + 0x28) =>
            {
                data.fill(0)
            }
            (0xfff48010, 4) if self.active_irq.is_some() => {
                let vector = u32::from(self.active_irq.unwrap());
                data.copy_from_slice(&(0x40000000 + vector * 4).to_be_bytes());
            }
            _ => {
                for (i, byte) in data.iter_mut().enumerate() {
                    *byte = self.regs.get(&(addr + i as u32)).copied().unwrap_or(0);
                }
            }
        }
    }

    fn write_mmio(&mut self, addr: u32, data: &[u8]) {
        if let Some((unit, offset)) = Can::locate(addr, data.len()) {
            self.can.write(unit, offset, data);
            return;
        }
        if GPIO_BANKS.iter().any(|&(base, ..)| {
            u64::from(addr) < u64::from(base + 0x1c)
                && u64::from(addr) + data.len() as u64 > u64::from(base + 0x14)
        }) {
            self.gpio_irq = None;
        }
        if let Some(command) = (INTC + 0x21)
            .checked_sub(addr)
            .and_then(|i| data.get(i as usize))
        {
            if command & 2 != 0 {
                self.software_irq = true;
            }
            if command & 1 != 0 {
                self.software_irq = false;
            }
        }
        if addr == DSPI_MCR && data.len() == 4 {
            let value = u32::from_be_bytes(data.try_into().unwrap());
            self.store(DSPI_MCR, &value.to_be_bytes());
            if value & 0x0000_0400 != 0 {
                self.spi_rx.clear();
                self.spi_rx_shift = None;
            } else if value & DSPI_DIS_RXF != 0 {
                self.spi_rx.truncate(1);
            }
            // CLR_TXF and CLR_RXF are self-clearing commands.
            self.store(DSPI_MCR, &(value & !0x0000_0c00).to_be_bytes());
            self.update_dspi_status();
            return;
        }
        if addr == DSPI_SR && data.len() == 4 {
            let clear = u32::from_be_bytes(data.try_into().unwrap());
            let status = self.stored_word(DSPI_SR) & !clear;
            self.store(DSPI_SR, &status.to_be_bytes());
            self.update_dspi_status();
            return;
        }
        if addr == DSPI_RSER && data.len() == 4 {
            self.store(DSPI_RSER, data);
            self.update_dspi_status();
            return;
        }
        if addr == DSPI_PUSHR && data.len() == 4 {
            let value = u32::from_be_bytes(data.try_into().unwrap());
            if let Err(error) = self.dspi_push(value) {
                self.device_error = Some(error.to_string());
            }
            return;
        }
        if addr == DMA_INT && data.len() == 4 {
            self.clear_dma_interrupts(u32::from_be_bytes(data.try_into().unwrap()));
            return;
        }
        if matches!(addr, DMA_SERQ | DMA_CERQ | DMA_CIRQ | DMA_SSBR) && data.len() == 1 {
            let mask = if data[0] & 0x40 != 0 {
                0xffff
            } else {
                u32::from(1u16.checked_shl(u32::from(data[0] & 0x3f)).unwrap_or(0))
            };
            match addr {
                DMA_SERQ => self.set_dma_enable(self.dma_enable | mask),
                DMA_CERQ => self.set_dma_enable(self.dma_enable & !mask),
                DMA_CIRQ => self.clear_dma_interrupts(mask),
                DMA_SSBR => self.dma_software |= mask,
                _ => unreachable!(),
            }
            return;
        }
        if addr == DMA_ERQ && data.len() == 4 {
            self.set_dma_enable(u32::from_be_bytes(data.try_into().unwrap()));
            return;
        }
        match (addr, data.len()) {
            (I2C..=0xffe30005, 1) => self.i2c.write((addr - I2C) as usize, data[0]),
            (PIT..=0xc3ff017f, 4) => self.pit.write(
                addr - PIT,
                u32::from_be_bytes(data.try_into().unwrap()),
                self.step,
            ),
            (0xc3f90014 | 0xc3f94014, 4) => {
                let flags = self.stored_word(addr) & !u32::from_be_bytes(data.try_into().unwrap());
                self.store(addr, &flags.to_be_bytes());
            }
            _ => {
                if addr == INTC + 0x18 {
                    self.active_irq = None;
                }
                self.store(addr, data);
            }
        }
    }
}

/// Advance each ready eDMA channel by at most one minor loop. Peripheral-driven
/// jobs are paced by DMAMUX and the DSPI request lines. Software requests
/// do not require a peripheral route.
pub fn service_dma(cpu: &mut Cpu, board: &Rc<RefCell<Board>>) -> Result<()> {
    board.borrow().check_devices()?;
    let software = {
        let mut board = board.borrow_mut();
        std::mem::take(&mut board.dma_software)
    };
    for channel in 0..16u8 {
        if software & (1 << channel) == 0 {
            continue;
        }
        let job = board.borrow().decode_dma_job(channel, true)?;
        if let Some(job) = job {
            if std::env::var("MICOM_TRACE_DMA").is_ok() {
                eprintln!(
                    "dma start ch{channel} software nbytes={} citer={}",
                    job.nbytes, job.iterations
                );
            }
            board.borrow_mut().insert_dma_job(job)?;
        }
    }
    for channel in 0..16u8 {
        let board_ref = board.borrow();
        if board_ref.dma_enable & (1 << channel) == 0 || board_ref.dma_jobs.contains_key(&channel) {
            continue;
        }
        let mux = board_ref
            .regs
            .get(&(DMAMUX + u32::from(channel)))
            .copied()
            .unwrap_or(0);
        if mux & 0xc0 != 0x80 || !matches!(mux & 0x3f, 9 | 10) {
            continue;
        }
        drop(board_ref);
        let Some(job) = board.borrow().decode_dma_job(channel, false)? else {
            continue;
        };
        if !board.borrow().dma_ready(&job) {
            continue;
        }
        if std::env::var("MICOM_TRACE_DMA").is_ok() {
            eprintln!(
                "dma start ch{channel} dspi nbytes={} citer={}",
                job.nbytes, job.iterations
            );
        }
        board.borrow_mut().insert_dma_job(job)?;
    }

    let channels: Vec<u8> = board.borrow().dma_jobs.keys().copied().collect();
    for channel in channels {
        let job = board.borrow().dma_jobs.get(&channel).cloned().unwrap();
        if !board.borrow().dma_ready(&job) {
            continue;
        }
        let mut job = job;
        transfer_dma_minor(cpu, board, &mut job)?;
        job.iterations -= 1;
        if job.iterations == 0 {
            board.borrow_mut().dma_jobs.remove(&channel);
            board.borrow_mut().dma_done(&job);
            if std::env::var("MICOM_TRACE_DMA").is_ok() {
                eprintln!("dma done ch{channel}");
            }
        } else {
            board.borrow_mut().dma_progress(&job);
            board.borrow_mut().dma_jobs.insert(channel, job);
        }
    }
    board.borrow().check_devices()
}

fn transfer_dma_minor(cpu: &mut Cpu, board: &Rc<RefCell<Board>>, job: &mut DmaJob) -> Result<()> {
    let mut data = vec![0; job.nbytes];
    for chunk in data.chunks_mut(job.source_size) {
        if job.source == DSPI_POPR {
            ensure!(
                matches!(chunk.len(), 1 | 4),
                "unsupported DSPI POPR DMA width"
            );
            let value = board.borrow_mut().dspi_pop();
            if chunk.len() == 1 {
                chunk[0] = value as u8;
            } else {
                chunk.copy_from_slice(&value.to_be_bytes());
            }
        } else {
            cpu.mem
                .read_bytes(u64::from(job.source), chunk, perm::READ)
                .with_context(|| format!("read eDMA source at {:#x}", job.source))?;
        }
        job.source = job.source.wrapping_add(job.source_offset as u32);
    }
    for chunk in data.chunks(job.destination_size) {
        if job.destination == DSPI_PUSHR {
            ensure!(chunk.len() == 4, "unsupported DSPI PUSHR DMA width");
            let value = u32::from_be_bytes(chunk.try_into().unwrap());
            board.borrow_mut().dspi_push(value)?;
        } else {
            cpu.mem
                .write_bytes(u64::from(job.destination), chunk, perm::WRITE)
                .with_context(|| format!("write eDMA destination at {:#x}", job.destination))?;
        }
        job.destination = job.destination.wrapping_add(job.destination_offset as u32);
    }
    Ok(())
}

pub struct Bus(pub Rc<RefCell<Board>>);

impl IoMemory for Bus {
    fn read(&mut self, address: u64, data: &mut [u8]) -> MemResult<()> {
        self.0.borrow_mut().read_mmio(address as u32, data);
        Ok(())
    }

    fn write(&mut self, address: u64, data: &[u8]) -> MemResult<()> {
        self.0.borrow_mut().write_mmio(address as u32, data);
        Ok(())
    }
}

fn word(cpu: &mut Cpu, address: u64) -> Result<u32> {
    let mut bytes = [0; 4];
    cpu.mem
        .read_bytes(address, &mut bytes, perm::READ)
        .with_context(|| format!("read word at {address:#x}"))?;
    Ok(u32::from_be_bytes(bytes))
}

fn half(cpu: &mut Cpu, address: u64) -> Result<u16> {
    let mut bytes = [0; 2];
    cpu.mem
        .read_bytes(address, &mut bytes, perm::READ)
        .with_context(|| format!("read halfword at {address:#x}"))?;
    Ok(u16::from_be_bytes(bytes))
}

fn read_buffer(cpu: &mut Cpu, address: u64, count: u64) -> Result<Vec<u8>> {
    let mut data = vec![0; count as usize];
    cpu.mem
        .read_bytes(address, &mut data, perm::READ)
        .with_context(|| format!("read transfer buffer at {address:#x}"))?;
    Ok(data)
}

#[cfg(test)]
mod tests {
    use super::*;
    use icicle_vm::cpu::mem::Mapping;

    fn board() -> Board {
        Board::new(vec![0; 0x114500], 512, nvm::Config::default())
    }

    fn ram(cpu: &mut Cpu) {
        assert!(cpu.mem.map_memory_len(
            0x40000000,
            0x18000,
            Mapping {
                perm: perm::READ | perm::WRITE | perm::EXEC | perm::INIT,
                value: 0,
            },
        ));
    }

    fn tcd(board: &mut Board, channel: u8, source: u32, destination: u32, size: u16, count: u16) {
        let base = DMA_TCD + 0x20 * u32::from(channel);
        let attribute = match size {
            1 => 0,
            4 => 2,
            _ => unreachable!(),
        };
        let attributes: u32 = (attribute << 8) | attribute;
        board.store(base, &source.to_be_bytes());
        board.store(base + 4, &(attributes << 16 | 4).to_be_bytes());
        board.store(base + 8, &u32::from(size).to_be_bytes());
        board.store(base + 0x10, &destination.to_be_bytes());
        board.store(base + 0x14, &(u32::from(count) << 16 | 1).to_be_bytes());
        board.store(base + 0x1c, &(u32::from(count) << 16 | 0x0a).to_be_bytes());
    }

    fn begin_read(board: &mut Board, address: u16) {
        board.dspi_push(0x8001_0003).unwrap();
        board
            .dspi_push(0x8001_0000 | u32::from(address >> 8))
            .unwrap();
        board
            .dspi_push(0x8001_0000 | u32::from(address as u8))
            .unwrap();
        board.write_mmio(DSPI_MCR, &0x400u32.to_be_bytes());
        assert_eq!(board.dspi_pop(), 0);
    }

    fn cpu_read(board: &mut Board, address: u16, output: &mut [u8]) {
        begin_read(board, address);
        let last = output.len() - 1;
        for (index, byte) in output.iter_mut().enumerate() {
            let cont = if index == last { 0 } else { 0x8000_0000 };
            board.dspi_push(0x0001_0000 | cont).unwrap();
            *byte = board.dspi_pop() as u8;
        }
    }

    #[test]
    fn finds_relocated_uart_channel_by_its_initialized_rx_slot() {
        let config = 0x250u32;
        let mut flash = vec![0; 0x400];
        flash[config as usize..][..UART1_CONFIG_RECORD.len()].copy_from_slice(&UART1_CONFIG_RECORD);
        let board = Board::new(flash, 512, nvm::Config::default());
        let mut vm = cpu::new().unwrap();
        ram(&mut vm.cpu);
        let slot = RAM_BASE + 0x580;
        vm.cpu
            .mem
            .write_bytes(slot, &config.to_be_bytes(), perm::WRITE)
            .unwrap();
        assert_eq!(board.uart1_slot(&mut vm.cpu).unwrap(), None);
        let desc = RAM_BASE as u32 + 0x7c0;
        vm.cpu
            .mem
            .write_bytes(slot + UART_RX_DESC_OFFSET, &desc.to_be_bytes(), perm::WRITE)
            .unwrap();
        assert_eq!(board.uart1_slot(&mut vm.cpu).unwrap(), Some(slot));
    }

    #[test]
    fn dspi_cpu_read_drains_command_fifo_before_payload() {
        let mut board = board();
        let mut marker = [0; 2];
        cpu_read(&mut board, 0x1a2, &mut marker);
        assert_eq!(marker, [1, 2]);
        assert!(board.spi_rx.is_empty());
    }

    #[test]
    fn reset_preserves_external_state_and_discards_inflight_io() {
        let mut live = board();
        let ready = live.clone();
        let frame = crate::can::Frame {
            unit: 1,
            id: 42,
            extended: false,
            data: "ab".into(),
        };
        live.can.pending.push_back(frame.clone());
        live.can.replies.insert(frame.clone(), frame.clone());
        live.can.received = 9;
        live.switches = 1234;
        for value in [0x55, 0xaa] {
            live.spi_memory.transfer(&mut [6], true).unwrap();
            live.spi_memory
                .transfer(&mut [2, 0, 0, value], true)
                .unwrap();
            live.spi_memory.transfer(&mut [3, 0], false).unwrap();
            live.spi_rx.push_back(1);
            live.set_pin(66, 1);
            live.reset_from(&ready);
            assert!(live.spi_rx.is_empty());
            assert_eq!(live.pins[66], 0);
            let mut cell = [0];
            cpu_read(&mut live, 0, &mut cell);
            assert_eq!(cell, [value]);
            assert_eq!(live.switches, 1234);
            assert_eq!(live.can.received, 9);
            assert_eq!(live.can.pending.front(), Some(&frame));
            assert_eq!(live.can.replies.get(&frame), Some(&frame));
        }
    }

    #[test]
    fn dspi_cpu_reads_generated_identity_records() {
        let config = nvm::Config {
            unit_serial: 42,
            mode: 1,
        };
        let image = config.image();
        let mut board = Board::new(vec![0; 0x114500], 512, config);
        for (address, size) in [(0x0000, 20), (0x0760, 38), (0x07b0, 13)] {
            let mut received = vec![0; size];
            cpu_read(&mut board, address, &mut received);
            assert_eq!(&received, &image[address as usize..address as usize + size]);
        }
    }

    #[test]
    fn dma_moves_complete_mirror_through_dspi() {
        let config = nvm::Config::default();
        let image = config.image();
        let board = Rc::new(RefCell::new(Board::new(vec![0; 0x114500], 512, config)));
        let mut vm = cpu::new().unwrap();
        ram(&mut vm.cpu);

        // Start 03 01 00 with CONT asserted, then discard command-phase RX
        // entries just as the firmware does before its payload transfer.
        begin_read(&mut board.borrow_mut(), 0x0100);

        const COUNT: usize = 0x1a8;
        let source = 0x4000_1000u32;
        let destination = 0x4000_2000u32;
        let mut commands = Vec::with_capacity(COUNT * 4);
        for index in 0..COUNT {
            let cont = if index + 1 == COUNT { 0 } else { 0x8000_0000 };
            commands.extend_from_slice(&(0x0001_0000u32 | cont).to_be_bytes());
        }
        vm.cpu
            .mem
            .write_bytes(u64::from(source), &commands, perm::WRITE)
            .unwrap();

        {
            let mut board = board.borrow_mut();
            tcd(&mut board, 3, source, DSPI_PUSHR, 4, COUNT as u16);
            tcd(&mut board, 4, DSPI_POPR, destination, 1, COUNT as u16);
            // TX reads bytes but writes 32-bit PUSHR commands. Apply final
            // address adjustments to verify major-loop completion as well.
            board.store(DMA_TCD + 0x20 * 3 + 4, &(2u32 << 16 | 1).to_be_bytes());
            board.store(DMA_TCD + 0x20 * 3 + 0x0c, &(-4i32).to_be_bytes());
            board.store(DMA_TCD + 0x20 * 4 + 0x18, &(-4i32).to_be_bytes());
            // Peripheral addresses have zero offsets; RAM advances by one element.
            board.store(
                DMA_TCD + 0x20 * 3 + 0x14,
                &((COUNT as u32) << 16).to_be_bytes(),
            );
            board.store(DMA_TCD + 0x20 * 4 + 4, &0u32.to_be_bytes());
            board.write_mmio(DMAMUX + 3, &[0x89]);
            board.write_mmio(DMAMUX + 4, &[0x8a]);
            board.write_mmio(DSPI_RSER, &0x0303_0000u32.to_be_bytes());
            board.write_mmio(DMA_ERQ, &0x18u32.to_be_bytes());
        }
        for _ in 0..=COUNT * 2 {
            service_dma(&mut vm.cpu, &board).unwrap();
            assert!(board.borrow().spi_rx.len() <= DSPI_FIFO_DEPTH);
            if board.borrow().dma_idle() {
                break;
            }
        }
        assert!(board.borrow().dma_idle());

        let mut received = [0; COUNT];
        vm.cpu
            .mem
            .read_bytes(u64::from(destination), &mut received, perm::READ)
            .unwrap();
        assert_eq!(&received, &image[0x100..0x100 + COUNT]);
        assert!(board.borrow().spi_rx.is_empty());
        let board_ref = board.borrow();
        assert_eq!(
            board_ref.stored_word(DMA_TCD + 0x20 * 3 + 0x1c) & 0x80,
            0x80
        );
        assert_eq!(
            board_ref.stored_word(DMA_TCD + 0x20 * 4 + 0x1c) & 0x80,
            0x80
        );
        assert_eq!(
            board_ref.stored_word(DMA_TCD + 0x20 * 3),
            source + (COUNT * 4 - 4) as u32
        );
        assert_eq!(
            board_ref.stored_word(DMA_TCD + 0x20 * 4 + 0x10),
            destination + (COUNT - 4) as u32
        );
        assert_eq!(board_ref.stored_word(DSPI_SR) & 0x0008_0000, 0);
        assert_eq!(board_ref.stored_word(DMA_INT) & 0x18, 0x18);
        assert_eq!(board_ref.dma_enable & 0x18, 0);
        assert_eq!(board_ref.stored_word(DMA + 0x0c) & 0x18, 0);
        assert!(board_ref.peripheral_irqs.contains(&14));
        assert!(board_ref.peripheral_irqs.contains(&15));
        drop(board_ref);

        // Restart the completed descriptors. DONE must clear while the second
        // major loops are active and become set again only at completion.
        begin_read(&mut board.borrow_mut(), 0x0100);
        {
            let mut board = board.borrow_mut();
            board.store(DMA_TCD + 0x20 * 3, &source.to_be_bytes());
            board.store(DMA_TCD + 0x20 * 3 + 0x10, &DSPI_PUSHR.to_be_bytes());
            board.store(DMA_TCD + 0x20 * 4, &DSPI_POPR.to_be_bytes());
            board.store(DMA_TCD + 0x20 * 4 + 0x10, &destination.to_be_bytes());
            board.write_mmio(DMA + 0x0c, &0x18u32.to_be_bytes());
        }
        // TX restarts first; RX restarts on the next boundary when a reply is
        // available. Both must clear DONE before making progress.
        service_dma(&mut vm.cpu, &board).unwrap();
        service_dma(&mut vm.cpu, &board).unwrap();
        assert_eq!(
            board.borrow().stored_word(DMA_TCD + 0x20 * 3 + 0x1c) & 0x80,
            0
        );
        assert_eq!(
            board.borrow().stored_word(DMA_TCD + 0x20 * 4 + 0x1c) & 0x80,
            0
        );
        for _ in 0..=COUNT * 2 {
            service_dma(&mut vm.cpu, &board).unwrap();
            if board.borrow().dma_idle() {
                break;
            }
        }
        assert!(board.borrow().dma_idle());
        assert_eq!(
            board.borrow().stored_word(DMA_TCD + 0x20 * 3 + 0x1c) & 0x80,
            0x80
        );
        assert_eq!(
            board.borrow().stored_word(DMA_TCD + 0x20 * 4 + 0x1c) & 0x80,
            0x80
        );
    }

    #[test]
    fn dspi_command_dma_completes_without_draining_receive_buffer() {
        let board = Rc::new(RefCell::new(board()));
        let mut vm = cpu::new().unwrap();
        ram(&mut vm.cpu);
        let source = 0x4000_1000;
        let count = 3;
        let commands: Vec<u8> = [0x8001_0003u32, 0x8001_0007, 0x8001_00b0]
            .into_iter()
            .flat_map(u32::to_be_bytes)
            .collect();
        vm.cpu
            .mem
            .write_bytes(u64::from(source), &commands, perm::WRITE)
            .unwrap();

        let descriptor = DMA_TCD + 0x20 * 8;
        {
            let mut board = board.borrow_mut();
            tcd(&mut board, 8, source, DSPI_PUSHR, 4, count);
            board.store(descriptor + 0x14, &(u32::from(count) << 16).to_be_bytes());
            board.write_mmio(DSPI_MCR, &(DSPI_ROOE | DSPI_DIS_RXF).to_be_bytes());
            board.write_mmio(DMAMUX + 8, &[0x89]);
            board.write_mmio(DMA_SERQ, &[8]);
        }
        // SERQ arms the peripheral request. It cannot start the transfer
        // before the DSPI's transmit request is enabled.
        service_dma(&mut vm.cpu, &board).unwrap();
        assert_eq!(board.borrow().stored_word(descriptor), source);
        assert_eq!(board.borrow().stored_word(DMA_ERQ), 1 << 8);
        board
            .borrow_mut()
            .write_mmio(DSPI_RSER, &0x0300_0000u32.to_be_bytes());
        for _ in 0..count {
            service_dma(&mut vm.cpu, &board).unwrap();
        }

        let mut board = board.borrow_mut();
        assert!(board.dma_idle());
        assert_eq!(board.spi_rx.len(), 1);
        assert_ne!(board.stored_word(DSPI_SR) & 0x0008_0000, 0);
        assert_eq!(board.stored_word(DMA_INT), 1 << 8);
        assert_eq!(board.interrupt(), Some(19));
        board.write_mmio(DMA_CIRQ, &[8]);
        board.write_mmio(INTC + 0x18, &0u32.to_be_bytes());
        assert_eq!(board.stored_word(DMA_INT), 0);
        assert_eq!(board.interrupt(), None);

        board.write_mmio(DSPI_MCR, &(DSPI_ROOE | DSPI_DIS_RXF | 0x400).to_be_bytes());
        board.dspi_push(0x8001_0000).unwrap();
        board.dspi_push(0x0001_0000).unwrap();
        assert_eq!(board.spi_rx.len(), 1);
        assert_eq!(board.dspi_pop(), u32::from(b'9'));
        assert_eq!(board.dspi_pop(), u32::from(b'6'));
    }

    #[test]
    fn fifth_reply_sets_overflow_without_clearing_tx_ready() {
        let mut board = board();
        board.write_mmio(DSPI_RSER, &0x0008_0000u32.to_be_bytes());
        for value in [
            0x8001_0003,
            0x8001_0001,
            0x8001_00a2,
            0x8001_0000,
            0x0001_0000,
        ] {
            board.dspi_push(value).unwrap();
        }
        assert_eq!(board.spi_rx.len(), DSPI_FIFO_DEPTH);
        assert_ne!(board.stored_word(DSPI_SR) & 0x0008_0000, 0);
        assert_ne!(board.stored_word(DSPI_SR) & 0x0200_0000, 0);
        assert!(board.peripheral_irqs.contains(&211));
    }

    #[test]
    fn peripheral_enable_does_not_start_non_dspi_tcd() {
        let board = Rc::new(RefCell::new(board()));
        let mut vm = cpu::new().unwrap();
        ram(&mut vm.cpu);
        let source = 0x4000_1000u32;
        let destination = 0x4000_2000u32;
        vm.cpu
            .mem
            .write_bytes(u64::from(source), &[0xaa], perm::WRITE)
            .unwrap();
        {
            let mut board = board.borrow_mut();
            tcd(&mut board, 5, source, destination, 1, 1);
            // LINFlex1 RX, enabled in DMAMUX and ERQ but without a UART model
            // request. It must not be mistaken for a software or DSPI request.
            board.write_mmio(DMAMUX + 5, &[0x80 | 35]);
            board.write_mmio(DMA + 0x0c, &(1u32 << 5).to_be_bytes());
        }
        service_dma(&mut vm.cpu, &board).unwrap();
        let mut received = [0];
        vm.cpu
            .mem
            .read_bytes(u64::from(destination), &mut received, perm::READ)
            .unwrap();
        assert_eq!(received, [0]);
        assert!(board.borrow().dma_idle());
        assert_eq!(
            board.borrow().stored_word(DMA_TCD + 0x20 * 5 + 0x1c) & 0x80,
            0
        );
    }
}
