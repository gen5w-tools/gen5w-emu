mod board;
mod can;
mod cpu;
mod devices;
mod frames;
mod inputs;
mod nvm;

use anyhow::{Context, Result, bail, ensure};
use board::{Board, Bus, UartTx, service_dma};
use clap::Parser;
use icicle_vm::{
    Vm, VmExit,
    cpu::mem::{Mapping, perm},
};
use inputs::{VehicleProfile, VehicleState};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};
use std::{
    cell::RefCell,
    collections::VecDeque,
    fs::{self, File},
    io::{self, Read, Write},
    path::PathBuf,
    rc::Rc,
    sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
    },
    time::{Duration, Instant},
};

const FLASH_SIZE: u64 = 0x180000;
const RAM_BASE: u64 = 0x40000000;
const RAM_SIZE: u64 = 0x18000;
const WARMUP: u64 = 6_000_000;
const UART_INIT_LIMIT: u64 = 24_000_000;
const UART_LIMIT: usize = 65536;
const SERVICE_INTERVAL: u64 = 1024;
// Stock SPI switch scan reports reverse on bit 6 and wake on bit 10.
const WAKE_SWITCHES: u32 = 0x01fc_1c00;

#[derive(Parser)]
#[command(version, about = "Run packaged MPC5607B firmware on Icicle")]
struct Args {
    flash: PathBuf,
    #[arg(long)]
    out: PathBuf,
    /// Stop after this many guest instructions (zero runs continuously).
    #[arg(long, default_value_t = 0)]
    steps: u64,
    /// Attach raw UART1 to stdin and stdout after initialization.
    #[arg(long)]
    uart_stdio: bool,
    #[arg(long, value_parser = clap::value_parser!(u16).range(0..=1023), default_value_t = 512)]
    adc_sample: u16,
    #[arg(long)]
    vehicle_events: Option<PathBuf>,
    /// Synthetic unit number written to the fresh SPI NVM identity record.
    #[arg(long, value_parser = clap::value_parser!(u32).range(0..=99_999), default_value_t = 1)]
    nvm_unit_serial: u32,
    /// Mode written to the fresh SPI NVM validity record (0 or 1).
    #[arg(long, value_parser = clap::value_parser!(u8).range(0..=1), default_value_t = 1)]
    nvm_mode: u8,
}

struct Link {
    rx: VecDeque<u8>,
    tx: VecDeque<u8>,
}

impl Link {
    fn open() -> Result<Self> {
        for fd in [libc::STDIN_FILENO, libc::STDOUT_FILENO] {
            // Only the child-owned ends of the UART pipes are made nonblocking.
            let flags = unsafe { libc::fcntl(fd, libc::F_GETFL) };
            if flags < 0 || unsafe { libc::fcntl(fd, libc::F_SETFL, flags | libc::O_NONBLOCK) } < 0
            {
                return Err(io::Error::last_os_error()).context("configure UART pipes");
            }
        }
        Ok(Self {
            rx: VecDeque::new(),
            tx: VecDeque::new(),
        })
    }

    fn poll(&mut self) -> io::Result<bool> {
        while !self.tx.is_empty() {
            let data = self.tx.as_slices().0;
            // Raw writes avoid stdout's line buffer, which would hold binary UART bytes.
            let count =
                unsafe { libc::write(libc::STDOUT_FILENO, data.as_ptr().cast(), data.len()) };
            match io_count(count) {
                Ok(0) => return Err(io::ErrorKind::WriteZero.into()),
                Ok(count) => {
                    self.tx.drain(..count);
                }
                Err(err) if err.kind() == io::ErrorKind::Interrupted => continue,
                Err(err) if err.kind() == io::ErrorKind::WouldBlock => break,
                Err(err) if err.kind() == io::ErrorKind::BrokenPipe => return Ok(false),
                Err(err) => return Err(err),
            }
        }
        let mut data = [0; 4096];
        let count = data.len().min(UART_LIMIT - self.rx.len());
        if count == 0 {
            return Ok(true);
        }
        let count = unsafe { libc::read(libc::STDIN_FILENO, data.as_mut_ptr().cast(), count) };
        match io_count(count) {
            Ok(0) => return Ok(false),
            Ok(count) => self.rx.extend(&data[..count]),
            Err(err)
                if matches!(
                    err.kind(),
                    io::ErrorKind::Interrupted | io::ErrorKind::WouldBlock
                ) => {}
            Err(err) => return Err(err),
        }
        Ok(true)
    }
}

fn io_count(count: isize) -> io::Result<usize> {
    usize::try_from(count).map_err(|_| io::Error::last_os_error())
}

struct Output {
    // Instructions retired before restoring the UART-ready checkpoint.
    step_offset: u64,
    path: PathBuf,
    events: File,
    captures: [Option<File>; 8],
}

impl Output {
    fn new(path: PathBuf) -> Result<Self> {
        fs::create_dir_all(&path)?;
        ensure!(
            path.read_dir()?.next().is_none(),
            "output directory must be empty"
        );
        let events = File::create_new(path.join("live.jsonl"))?;
        Ok(Self {
            path,
            events,
            captures: Default::default(),
            step_offset: 0,
        })
    }

    fn steps(&self, vm: &Vm) -> u64 {
        self.step_offset.saturating_add(vm.cpu.icount)
    }

    fn event(&mut self, vm: &Vm, kind: &str, mut fields: Value) -> Result<()> {
        fields["kind"] = kind.into();
        fields["step"] = self.steps(vm).into();
        fields["pc"] = format!("{:#x}", vm.cpu.read_pc()).into();
        writeln!(self.events, "{fields}")?;
        Ok(())
    }

    fn transmit(&mut self, vm: &Vm, tx: UartTx, link: Option<&mut Link>) -> Result<()> {
        let capture = &mut self.captures[tx.channel as usize];
        if capture.is_none() {
            *capture = Some(File::create_new(
                self.path.join(format!("uart{}-tx.bin", tx.channel)),
            )?);
        }
        capture.as_mut().unwrap().write_all(&tx.bytes)?;
        self.event(
            vm,
            "uart-tx",
            json!({"channel": tx.channel, "data": hex::encode(&tx.bytes)}),
        )?;
        if tx.channel == 1
            && let Some(link) = link
        {
            ensure!(
                link.tx.len() + tx.bytes.len() <= UART_LIMIT,
                "UART transmit queue full"
            );
            link.tx.extend(tx.bytes);
        }
        Ok(())
    }
}

fn initialize(vm: &mut Vm, board: Rc<RefCell<Board>>) -> Result<()> {
    let entry;
    {
        let board = board.borrow();
        let flash = board.flash();
        entry = u64::from(u32::from_be_bytes(flash[4..8].try_into()?));
        ensure!(
            vm.cpu.mem.map_memory_len(
                0,
                FLASH_SIZE,
                Mapping {
                    perm: perm::NONE,
                    value: 0
                }
            ),
            "map flash"
        );
        vm.cpu.mem.write_bytes(0, flash, perm::NONE)?;
    }
    vm.cpu
        .mem
        .update_perm(0, FLASH_SIZE, perm::READ | perm::EXEC | perm::INIT)?;
    ensure!(
        vm.cpu.mem.map_memory_len(
            RAM_BASE,
            RAM_SIZE,
            Mapping {
                perm: perm::READ | perm::WRITE | perm::EXEC | perm::INIT,
                value: 0,
            }
        ),
        "map SRAM"
    );
    let bus = vm.cpu.mem.register_io_handler(Bus(board));
    for (base, len) in [(0xc3f00000, 0x100000), (0xffe00000, 0x200000)] {
        ensure!(
            vm.cpu.mem.map_memory_len(base, len, bus),
            "map peripheral window at {base:#x}"
        );
    }
    (vm.cpu.arch.on_boot)(&mut vm.cpu, entry);
    Ok(())
}

#[derive(Debug, PartialEq)]
enum ApEvent {
    Level(u8),
    Reset,
}

// One byte per event. Preserve the order of resets and GPA22 edges.
fn read_ap_event(source: &mut impl Read) -> Result<Option<ApEvent>> {
    let mut byte = [0];
    if source.read(&mut byte)? == 0 {
        return Ok(None);
    }
    match byte[0] {
        level @ 0..=1 => Ok(Some(ApEvent::Level(level))),
        2 => Ok(Some(ApEvent::Reset)),
        value => bail!("invalid AP event {value}"),
    }
}

#[test]
fn ap_reset_is_distinct_from_pin_transitions() {
    let mut stream = &[1, 0, 2, 2, 1, 3][..];
    for event in [
        ApEvent::Level(1),
        ApEvent::Level(0),
        ApEvent::Reset,
        ApEvent::Reset,
        ApEvent::Level(1),
    ] {
        assert_eq!(read_ap_event(&mut stream).unwrap(), Some(event));
    }
    assert!(read_ap_event(&mut stream).is_err());
    assert_eq!(read_ap_event(&mut stream).unwrap(), None);
}

fn poll_gpio(output: &Output, file: &mut Option<File>) -> Result<Option<ApEvent>> {
    if file.is_none() {
        match File::open(output.path.join("ap-request.gpio")) {
            Ok(source) => *file = Some(source),
            Err(err) if err.kind() == io::ErrorKind::NotFound => return Ok(None),
            Err(err) => return Err(err.into()),
        }
    }
    read_ap_event(file.as_mut().unwrap())
}

fn poll_vehicle(
    output: &mut Output,
    vm: &Vm,
    previous: &mut Vec<u8>,
    board: &mut Board,
    profile: &VehicleProfile,
) -> Result<()> {
    let path = output.path.join("vehicle-state.json");
    let mut data = Vec::new();
    match File::open(path).and_then(|file| file.take(16385).read_to_end(&mut data)) {
        Ok(_) => {}
        Err(err) if err.kind() == io::ErrorKind::NotFound => return Ok(()),
        Err(err) => {
            return output.event(
                vm,
                "vehicle-state-invalid",
                json!({"detail": err.to_string()}),
            );
        }
    }
    if data == *previous {
        return Ok(());
    }
    *previous = data;
    match VehicleState::parse(previous, board.can.pending.len()) {
        Ok(state) => {
            if let Some(switches) = state.switches {
                board.switches = switches;
                output.event(
                    vm,
                    "switch-inputs",
                    json!({"value": format!("{switches:#x}")}),
                )?;
            }
            board.can.pending.extend(state.frames);
            if let Some(replies) = state.replies {
                board.can.replies.clone_from(&profile.replies);
                board.can.replies.extend(replies);
            }
        }
        Err(err) => output.event(
            vm,
            "vehicle-state-invalid",
            json!({"detail": err.to_string()}),
        )?,
    }
    Ok(())
}

fn advance(vm: &mut Vm, board: &mut Board) {
    board.step = vm.cpu.icount;
    let msr = cpu::read(&mut vm.cpu, "MSR");
    if msr & cpu::MSR_EE == 0 {
        return;
    }
    if board.interrupt().is_none() {
        return;
    }
    let current = vm.cpu.read_pc();
    cpu::write(&mut vm.cpu, "SRR0", current);
    cpu::write(&mut vm.cpu, "SRR1", msr);
    cpu::write(&mut vm.cpu, "MSR", msr & !cpu::MSR_EE);
    let ivpr = cpu::read(&mut vm.cpu, "spr03f");
    vm.cpu.write_pc((ivpr & 0xffff0000) | 0x40);
}

fn step(vm: &mut Vm) -> Result<()> {
    match vm.step(1) {
        VmExit::InstructionLimit => Ok(()),
        reason => bail!(
            "Icicle stopped at {:#x}, instruction {}: {reason:?}",
            vm.cpu.read_pc(),
            vm.cpu.icount
        ),
    }
}

fn run(
    args: &Args,
    vm: &mut Vm,
    board: Rc<RefCell<Board>>,
    output: &mut Output,
    mut profile: VehicleProfile,
    stopping: &AtomicBool,
) -> Result<()> {
    let end = if args.steps == 0 {
        u64::MAX
    } else {
        args.steps
    };
    let mut checkpoint = None;
    let mut reset_held = false;
    let mut next_service = 0;
    let mut switch_scheduled = true;
    let mut gpio_file = None;
    let mut gpio_poll = Instant::now();
    let mut vehicle_data = Vec::new();
    let mut vehicle_poll = Instant::now();
    let transfers = board.borrow().drivers.transfers;
    let mut link = None;
    let mut ready_at = None;
    let mut next_uart_probe = WARMUP;
    let mut uart_slot = None;
    while output.steps(vm) < end {
        let now = vm.cpu.icount;
        if switch_scheduled && now >= 2_000_000 {
            board.borrow_mut().switches = WAKE_SWITCHES;
            switch_scheduled = false;
        }
        if now >= next_service {
            if stopping.load(Ordering::Relaxed) {
                break;
            }
            next_service = now.saturating_add(SERVICE_INTERVAL);
            if now < WARMUP {
                next_service = next_service.min(WARMUP);
            }
            if !reset_held {
                let mut board = board.borrow_mut();
                profile.poll(output.steps(vm), &mut board.can.pending);
                board.can.poll();
                for event in board.can.events() {
                    let (name, fields) = match event {
                        can::Event::Transmit(frame) => ("can-tx", serde_json::to_value(frame)?),
                        can::Event::Receive(frame, mailbox) => {
                            let mut fields = serde_json::to_value(frame)?;
                            fields["mailbox"] = mailbox.into();
                            ("can-rx", fields)
                        }
                        can::Event::ReplyDropped(frame) => {
                            ("can-reply-dropped", serde_json::to_value(frame)?)
                        }
                    };
                    output.event(vm, name, fields)?;
                }
            }
            if ready_at.is_none() && now >= next_uart_probe {
                uart_slot = board.borrow().uart1_slot(&mut vm.cpu)?;
                if uart_slot.is_some() {
                    if args.uart_stdio {
                        // Capture the running firmware before QEMU can request BSP.
                        checkpoint = Some((vm.snapshot(), board.borrow().clone()));
                        link = Some(Link::open()?);
                        File::create_new(output.path.join("uart-ready"))?;
                    }
                    ready_at = Some(Instant::now());
                    eprintln!("MICOM UART1 ready at instruction {now}");
                } else {
                    ensure!(
                        now < UART_INIT_LIMIT,
                        "MICOM did not initialize the modeled LINFlex1 UART"
                    );
                    next_uart_probe = now + 262_144;
                }
            }
            if let (Some(link), Some(slot)) = (&mut link, uart_slot) {
                if !link.poll().context("poll UART pipes")? {
                    break;
                }
                if reset_held {
                    // Discard bytes still in the pipe from the previous session.
                    link.rx.clear();
                }
                if Instant::now() >= gpio_poll {
                    gpio_poll = Instant::now() + Duration::from_millis(1);
                    match poll_gpio(output, &mut gpio_file)? {
                        Some(ApEvent::Level(level)) => {
                            if reset_held && level == 1 {
                                reset_held = false;
                                ready_at = Some(Instant::now());
                            }
                            board.borrow_mut().set_pin(66, level);
                            output.event(vm, "gpio-edge", json!({"pin": 66, "value": level}))?;
                        }
                        Some(ApEvent::Reset) => {
                            let (cpu, peripherals) =
                                checkpoint.as_ref().context("missing UART checkpoint")?;
                            vm.restore(cpu);
                            board.borrow_mut().reset_from(peripherals);
                            output.step_offset += now - vm.cpu.icount;
                            // Hold at UART readiness until the AP requests BSP.
                            // Running ahead can miss the loader's first read.
                            reset_held = true;
                            next_service = vm.cpu.icount;
                            link.tx.clear();
                            link.rx.clear();
                            output.event(vm, "micom-reset", json!({}))?;
                            continue;
                        }
                        None => {}
                    }
                }
                if reset_held {
                    next_service = now;
                    std::thread::sleep(Duration::from_millis(1));
                    continue;
                }
                let bytes = Board::uart_receive(&mut vm.cpu, slot, &mut link.rx)?;
                if !bytes.is_empty() {
                    output.event(
                        vm,
                        "uart-rx",
                        json!({"channel": 1, "data": hex::encode(bytes)}),
                    )?;
                }
            }
            if let Some(start) = ready_at {
                if Instant::now() >= vehicle_poll {
                    poll_vehicle(
                        output,
                        vm,
                        &mut vehicle_data,
                        &mut board.borrow_mut(),
                        &profile,
                    )?;
                    vehicle_poll = Instant::now() + Duration::from_millis(200);
                }
                // Keep virtual clocks advancing without consuming an entire host core.
                if args.uart_stdio {
                    let target = Duration::from_micros(now.saturating_sub(next_uart_probe) / 2);
                    if target > start.elapsed() + Duration::from_millis(1) {
                        std::thread::sleep(target.saturating_sub(start.elapsed()));
                    }
                }
            }
        }
        advance(vm, &mut board.borrow_mut());
        if transfers.contains(&Some(vm.cpu.read_pc())) {
            let (handled, tx) = board.borrow_mut().transfer(&mut vm.cpu)?;
            if let Some(tx) = tx {
                output.transmit(vm, tx, link.as_mut())?;
            }
            if handled {
                continue;
            }
        }
        // Check INTC before each instruction. Delaying a pending interrupt
        // past the firmware's short interrupt-mask windows changes scheduling.
        step(vm)?;
        service_dma(&mut vm.cpu, &board)?;
    }
    Ok(())
}

fn main() -> Result<()> {
    let args = Args::parse();
    let file = File::open(&args.flash).context("open packaged MICOM flash")?;
    let mut flash = Vec::new();
    file.take(FLASH_SIZE + 1).read_to_end(&mut flash)?;
    let flash_hash = hex::encode(Sha256::digest(&flash));
    ensure!(
        flash.len() as u64 == FLASH_SIZE && flash.starts_with(&[0, 0x5a, 0, 0]),
        "expected a 1.5 MiB MPC5607B flash with a VLE boot header"
    );
    let entry = u32::from_be_bytes(flash[4..8].try_into()?);
    ensure!(
        entry >= 8 && u64::from(entry) < FLASH_SIZE && entry.is_multiple_of(2),
        "MICOM boot entry is outside the flash or unaligned"
    );
    let profile = args
        .vehicle_events
        .as_deref()
        .map(VehicleProfile::load)
        .transpose()?
        .unwrap_or_default();
    let nvm = nvm::Config {
        unit_serial: args.nvm_unit_serial,
        mode: args.nvm_mode,
    }
    .validate()?;
    let board = Rc::new(RefCell::new(Board::new(flash, args.adc_sample, nvm)));
    board.borrow_mut().can.replies.clone_from(&profile.replies);
    let mut output = Output::new(args.out.clone()).context("open MICOM output directory")?;
    let mut vm = cpu::new()?;
    initialize(&mut vm, board.clone())?;
    let stopping = Arc::new(AtomicBool::new(false));
    for signal in [libc::SIGTERM, libc::SIGINT] {
        signal_hook::flag::register(signal, stopping.clone())?;
    }
    let result = run(
        &args,
        &mut vm,
        board.clone(),
        &mut output,
        profile,
        &stopping,
    );
    let summary = json!({
        "engine": "icicle", "flash_sha256": flash_hash, "steps": output.steps(&vm),
        "pc": format!("{:#x}", vm.cpu.read_pc()),
        "uart1_open": board.borrow().uart1_slot(&mut vm.cpu).ok().flatten().is_some(),
        "can_received": board.borrow().can.received,
        "error": result.as_ref().err().map(|err| format!("{err:#}")),
    });
    fs::write(output.path.join("result.json"), format!("{summary}\n"))?;
    eprintln!("{summary}");
    result
}
