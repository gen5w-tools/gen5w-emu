use anyhow::{Context, Result, ensure};
use icicle_vm::Vm;
use icicle_vm::cpu::{Arch, Config, Cpu, ValueSource, cpu::CallCov, exec::helpers, lifter};
use pcode::{Value, VarNode};

pub const MSR_EE: u64 = 0x8000;

fn boot(cpu: &mut Cpu, entry: u64) {
    cpu.reset();
    cpu.write_pc(entry);
}

pub fn register(cpu: &Cpu, name: &str) -> VarNode {
    cpu.arch.sleigh.get_varnode(name).expect("e200 register")
}

pub fn read(cpu: &mut Cpu, name: &str) -> u64 {
    cpu.read_reg(register(cpu, name))
}

pub fn write(cpu: &mut Cpu, name: &str, value: u64) {
    cpu.write_reg(register(cpu, name), value);
}

fn barrier(_: &mut Cpu, _: VarNode, _: [Value; 2]) {
    // The virtual core and its MMIO bus execute synchronously.
}

fn restore_msr(cpu: &mut Cpu, dst: VarNode, args: [Value; 2]) {
    let saved = cpu.read::<u32>(args[1]);
    cpu.write_trunc(dst, u64::from(saved));
}

fn set_external_enable(cpu: &mut Cpu, enabled: bool) {
    let msr = (read(cpu, "MSR") & !MSR_EE) | if enabled { MSR_EE } else { 0 };
    write(cpu, "MSR", msr);
}

fn wrteei(cpu: &mut Cpu, _: VarNode, args: [Value; 2]) {
    set_external_enable(cpu, cpu.read::<u8>(args[0]) & 1 != 0);
}

fn wrtee(cpu: &mut Cpu, _: VarNode, args: [Value; 2]) {
    set_external_enable(cpu, cpu.read::<u32>(args[0]) & 0x8000 != 0);
}

fn register_helpers(cpu: &mut Cpu, helpers: &[(&str, helpers::PcodeOpHelper)]) {
    for &(name, helper) in helpers {
        if let Some(id) = cpu.arch.sleigh.get_userop(name) {
            cpu.set_helper(id, helper);
        }
    }
}

pub fn new() -> Result<Vm> {
    // Keep the processor description inside the executable so the installed
    // companion needs neither a Ghidra tree nor an environment override.
    macro_rules! spec {
        ($($name:literal),+ $(,)?) => {
            [$(($name.to_owned(), include_str!(concat!("../spec/", $name)).to_owned())),+]
                .into_iter().collect()
        };
    }
    let mut sleigh = sleigh_compile::from_data(
        "micom_vle.slaspec",
        spec![
            "micom_vle.slaspec",
            "ppc_common.sinc",
            "ppc_vle.sinc",
            "evx.sinc",
            "quicciii.sinc",
            "Scalar_SPFP.sinc",
            "SPE_APU.sinc",
            "ppc_instructions.sinc",
            "ppc_embedded.sinc",
            "lmwInstructions.sinc",
            "lswInstructions.sinc",
            "mulhwInstructions.sinc",
            "stmwInstructions.sinc",
            "stswiInstructions.sinc",
        ],
    )
    .map_err(anyhow::Error::msg)
    .context("compile the embedded e200 VLE description")?;
    ensure!(
        sleigh.default_space_size == 4 && sleigh.big_endian,
        "invalid e200 address space"
    );
    let mut context = 0;
    sleigh
        .get_context_field("vle")
        .context("missing VLE decode context")?
        .field
        .set(&mut context, 1);

    let config = Config::from_target_triple("powerpc-unknown-none");
    let arch = Arch {
        triple: config.triple,
        reg_pc: sleigh.get_varnode("pc").context("missing pc")?,
        reg_next_pc: sleigh
            .add_custom_reg("NEXT_PC", 8)
            .context("allocate NEXT_PC")?,
        reg_sp: sleigh.get_varnode("r1").context("missing r1")?,
        reg_isa_mode: None,
        isa_mode_context: vec![context],
        reg_init: vec![],
        temporaries: vec![],
        calling_cov: CallCov {
            integers: vec![],
            stack_align: 4,
            stack_offset: 0,
        },
        on_boot: boot,
        sleigh,
    };
    let mut cpu = Cpu::new_boxed(arch);
    cpu.enable_shadow_stack = false;
    let mut lifter = lifter::BlockLifter::new(
        lifter::Settings::default(),
        lifter::InstructionLifter::new(),
    );
    lifter::get_injectors(&mut cpu, &mut lifter.op_injectors);
    let mut vm = Vm::new(cpu, lifter);
    register_helpers(&mut vm.cpu, helpers::HELPERS);
    register_helpers(
        &mut vm.cpu,
        &[
            ("memoryBarrier", barrier),
            ("instructionSynchronize", barrier),
            ("enforceInOrderExecutionIO", barrier),
            ("sync", barrier),
            ("isync", barrier),
            ("returnFromInterrupt", restore_msr),
            ("WriteExternalEnableImmediate", wrteei),
            ("WriteExternalEnable", wrtee),
        ],
    );
    Ok(vm)
}

#[cfg(test)]
mod tests {
    use super::*;
    use icicle_vm::{
        VmExit,
        cpu::mem::{Mapping, perm},
    };

    #[test]
    fn vle_uses_unsigned_masks_in_both_instruction_widths() -> Result<()> {
        let mut vm = new()?;
        let code = [
            0x62, 0x14, // se_bgeni r4, 1
            0x74, 0x85, 0x07, 0xc7, // e_rlwinm r5, r4, 0, 31, 3
            0x74, 0x86, 0x07, 0xc6, // e_rlwimi r6, r4, 0, 31, 3
        ];
        assert!(vm.cpu.mem.map_memory_len(
            0,
            0x1000,
            Mapping {
                perm: perm::READ | perm::WRITE | perm::EXEC | perm::INIT,
                value: 0,
            }
        ));
        vm.cpu.mem.write_bytes(0, &code, perm::WRITE)?;
        boot(&mut vm.cpu, 0);
        write(&mut vm.cpu, "r6", u32::MAX.into());
        assert_eq!(vm.step(3), VmExit::InstructionLimit);
        assert_eq!(read(&mut vm.cpu, "r4"), 0x4000_0000);
        assert_eq!(read(&mut vm.cpu, "r5"), 0x4000_0000);
        assert_eq!(read(&mut vm.cpu, "r6"), 0x4fff_fffe);
        Ok(())
    }
}
