use anyhow::{Result, ensure};
use serde::{Deserialize, Serialize};
use std::collections::{HashMap, VecDeque};

pub const QUEUE_LIMIT: usize = 4096;

#[derive(Clone, Debug, Deserialize, Eq, Hash, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Frame {
    pub unit: usize,
    pub id: u32,
    #[serde(default)]
    pub extended: bool,
    pub data: String,
}

impl Frame {
    pub fn normalize(&mut self) -> Result<()> {
        let bytes = decode(&self.data)?;
        ensure!(
            self.unit < 6
                && self.id < (1 << if self.extended { 29 } else { 11 })
                && bytes.len() <= 8,
            "invalid classic CAN frame"
        );
        self.data = hex::encode(bytes);
        Ok(())
    }
}

pub fn decode(data: &str) -> Result<Vec<u8>> {
    let mut bytes = Vec::new();
    for part in data.split_ascii_whitespace() {
        bytes.extend(hex::decode(part)?);
    }
    Ok(bytes)
}

const MAILBOX_START: usize = 0x80;
const MAILBOX_END: usize = 0x480;

fn mailbox(offset: usize) -> Option<usize> {
    ((MAILBOX_START..MAILBOX_END).contains(&offset) && offset.is_multiple_of(16))
        .then(|| (offset - MAILBOX_START) / 16)
}

#[derive(Clone)]
struct Controller {
    regs: [u8; 0x1000],
    locked: u64,
}

impl Default for Controller {
    fn default() -> Self {
        Self {
            regs: [0; 0x1000],
            locked: 0,
        }
    }
}

impl Controller {
    fn get(&self, offset: usize) -> u32 {
        u32::from_be_bytes(self.regs[offset..offset + 4].try_into().unwrap())
    }

    fn put(&mut self, offset: usize, value: u32) {
        self.regs[offset..offset + 4].copy_from_slice(&value.to_be_bytes());
    }

    fn set_flag(&mut self, mb: usize) {
        let offset = if mb < 32 { 0x30 } else { 0x2c };
        self.put(offset, self.get(offset) | (1 << (mb % 32)));
    }

    fn read(&mut self, offset: usize, data: &mut [u8]) {
        let lock = mailbox(offset).map(|mb| 1u64 << mb);
        // FLEXCAN holds a single lock: reading a mailbox status register moves
        // it to that mailbox and releases whichever one was held before, and
        // reading the timer at offset 8 releases it entirely. The previous code
        // only ever added bits here, so firmware that read a mailbox and never
        // read the timer accumulated sixty-four of them: each mailbox it had
        // read stayed locked and FULL, `receive` skipped it, and once all of
        // them had been read the controller rejected every frame for good.
        //
        // Reading a different status register is what releases the last one, so
        // the mailbox being read now keeps its FULL code until the firmware
        // moves on - it must not see EMPTY while it is still taking the frame.
        if offset == 8 || lock.is_some_and(|bit| bit != self.locked) {
            for mb in 0..64 {
                if self.locked & (1 << mb) == 0 {
                    continue;
                }
                let reg = MAILBOX_START + mb * 16;
                let cs = self.get(reg);
                if matches!((cs >> 24) & 15, 2 | 6) {
                    self.put(reg, (cs & 0xf0ffffff) | 0x04000000);
                }
            }
            self.locked = 0;
        }
        if let Some(bit) = lock {
            // Hold the lock only while there is a frame here worth keeping. A
            // status read of an EMPTY (or transmit) mailbox must not lock it:
            // the firmware polls mailboxes while looking for frames, and a
            // spurious lock makes receive() skip the very box it wants to fill.
            let code = (self.get(offset) >> 24) & 15;
            self.locked = if matches!(code, 2 | 6) { bit } else { 0 };
        }
        data.copy_from_slice(&self.regs[offset..offset + data.len()]);
    }

    fn write(&mut self, unit: usize, offset: usize, data: &[u8]) -> Option<Frame> {
        for (reg, mask) in [(0x2c, u32::MAX), (0x30, u32::MAX), (0x20, 6)] {
            if reg <= offset && offset + data.len() <= reg + 4 {
                let mut bits = [0; 4];
                bits[offset - reg..offset - reg + data.len()].copy_from_slice(data);
                self.put(reg, self.get(reg) & !(u32::from_be_bytes(bits) & mask));
                return None;
            }
        }
        self.regs[offset..offset + data.len()].copy_from_slice(data);
        if offset < 4 {
            let mut mcr = self.get(0);
            if mcr & 0x02000000 != 0 {
                *self = Self::default();
                mcr &= !0x02000000;
            }
            mcr &= !0x09100000;
            if mcr & 0x80000000 != 0 {
                mcr |= 0x08100000;
            } else if mcr & 0x50000000 == 0x50000000 {
                mcr |= 0x09000000;
            }
            self.put(0, mcr);
        }
        let mb = mailbox(offset)?;
        let cs = self.get(offset);
        if (cs >> 24) & 15 != 12 {
            return None;
        }
        let extended = cs & 0x200000 != 0;
        let id_word = self.get(offset + 4);
        let id = if extended {
            id_word & 0x1fffffff
        } else {
            (id_word >> 18) & 0x7ff
        };
        let length = ((cs >> 16) & 15).min(8) as usize;
        let data = hex::encode(&self.regs[offset + 8..offset + 8 + length]);
        self.put(offset, (cs & 0xf0ffffff) | 0x08000000);
        self.set_flag(mb);
        Some(Frame {
            unit,
            id,
            extended,
            data,
        })
    }

    fn receive(&mut self, frame: &Frame) -> Option<usize> {
        let mcr = self.get(0);
        if mcr & 0x9b000000 != 0 {
            return None;
        }
        let id = if frame.extended {
            frame.id
        } else {
            frame.id << 18
        };
        for mb in 0..((mcr & 127) + 1).min(64) as usize {
            let offset = MAILBOX_START + 16 * mb;
            let cs = self.get(offset);
            if (cs >> 24) & 15 != 4
                || self.locked & (1 << mb) != 0
                || (cs & 0x200000 != 0) != frame.extended
            {
                continue;
            }
            let mask = self.get(if mcr & 0x10000 != 0 {
                0x880 + mb * 4
            } else {
                0x10
            });
            if (id ^ self.get(offset + 4)) & mask != 0 {
                continue;
            }
            let data = hex::decode(&frame.data).expect("validated CAN data");
            self.put(offset + 4, id);
            self.regs[offset + 8..offset + 16].fill(0);
            self.regs[offset + 8..offset + 8 + data.len()].copy_from_slice(&data);
            self.put(
                offset,
                (cs & 0xf00000) | 0x02000000 | ((data.len() as u32) << 16),
            );
            self.set_flag(mb);
            return Some(mb);
        }
        None
    }

    fn pending(&self) -> u64 {
        (u64::from(self.get(0x2c) & self.get(0x24)) << 32)
            | u64::from(self.get(0x30) & self.get(0x28))
    }
}

#[derive(Clone)]
pub enum Event {
    Transmit(Frame),
    Receive(Frame, usize),
    ReplyDropped(Frame),
}

#[derive(Clone, Default)]
pub struct Can {
    controllers: [Controller; 6],
    pub pending: VecDeque<Frame>,
    pub replies: HashMap<Frame, Frame>,
    pub received: u64,
    irq: Option<Option<u8>>,
    events: VecDeque<Event>,
}

impl Can {
    pub fn locate(address: u32, size: usize) -> Option<(usize, usize)> {
        let relative = (address.checked_sub(0xfffc0000)?) as usize;
        let unit = relative / 0x4000;
        let offset = relative % 0x4000;
        (unit < 6 && offset + size <= 0x1000).then_some((unit, offset))
    }

    pub fn read(&mut self, unit: usize, offset: usize, data: &mut [u8]) {
        self.controllers[unit].read(offset, data);
    }

    pub fn write(&mut self, unit: usize, offset: usize, data: &[u8]) {
        self.irq = None;
        let Some(tx) = self.controllers[unit].write(unit, offset, data) else {
            return;
        };
        if let Some(reply) = self.replies.get(&tx).cloned() {
            if self.pending.len() < QUEUE_LIMIT {
                self.pending.push_back(reply);
            } else {
                self.record(Event::ReplyDropped(reply));
            }
        }
        self.record(Event::Transmit(tx));
    }

    pub fn poll(&mut self) {
        let waiting = self.pending.len();
        for _ in 0..waiting {
            let frame = self.pending.pop_front().unwrap();
            if let Some(mailbox) = self.controllers[frame.unit].receive(&frame) {
                self.irq = None;
                self.received += 1;
                self.record(Event::Receive(frame, mailbox));
            } else {
                self.pending.push_back(frame);
            }
        }
    }

    fn record(&mut self, event: Event) {
        if self.events.len() == QUEUE_LIMIT {
            self.events.pop_front();
        }
        self.events.push_back(event);
    }

    pub fn events(&mut self) -> impl Iterator<Item = Event> + '_ {
        self.events.drain(..)
    }

    pub fn interrupt(&mut self, vectors: &[u8]) -> Option<u8> {
        if let Some(cached) = self.irq {
            return cached;
        }
        let mut result = None;
        for (unit, controller) in self.controllers.iter().enumerate() {
            let mut flags = controller.pending();
            while flags != 0 {
                let mb = flags.trailing_zeros() as usize;
                flags &= flags - 1;
                let group = if mb < 16 {
                    mb / 4
                } else if mb < 32 {
                    4
                } else {
                    5
                };
                let vector = vectors[group * 8 + unit];
                result = Some(result.map_or(vector, |current: u8| current.min(vector)));
            }
        }
        self.irq = Some(result);
        result
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn receives_matching_frame_and_acknowledges_irq() {
        let mut can = Can::default();
        can.write(0, 0x28, &1u32.to_be_bytes());
        can.write(0, 0x10, &(0x7ffu32 << 18).to_be_bytes());
        can.write(0, 0x84, &(0x123u32 << 18).to_be_bytes());
        can.write(0, 0x80, &0x04000000u32.to_be_bytes());

        for id in [0x124, 0x123] {
            can.pending.push_back(Frame {
                unit: 0,
                id,
                extended: false,
                data: "abcd".into(),
            });
        }
        let vectors = [73; 48];
        assert_eq!(can.interrupt(&vectors), None);
        can.poll();
        assert_eq!(can.pending.front().unwrap().id, 0x124);
        assert_eq!(can.received, 1);
        assert_eq!(can.interrupt(&vectors), Some(73));
        let mut data = [0; 4];
        can.read(0, 0x88, &mut data);
        assert_eq!(data, [0xab, 0xcd, 0, 0]);
        can.write(0, 0x32, &1u16.to_be_bytes());
        assert_eq!(can.interrupt(&vectors), None);
    }

    #[test]
    fn reading_the_next_mailbox_releases_the_last_one() {
        let mut can = Can::default();
        can.write(0, 0x28, &1u32.to_be_bytes());
        can.write(0, 0x10, &(0x7ffu32 << 18).to_be_bytes());
        can.write(0, 0x84, &(0x123u32 << 18).to_be_bytes());
        can.write(0, 0x80, &0x04000000u32.to_be_bytes());

        can.pending.push_back(Frame {
            unit: 0,
            id: 0x123,
            extended: false,
            data: "abcd".into(),
        });
        can.poll();
        assert_eq!(can.received, 1);

        // The firmware takes the frame, status first. That read has to still
        // report FULL - a driver that checks the code would drop it otherwise.
        let mut regs = [0; 8];
        can.read(0, 0x80, &mut regs);
        assert_eq!(regs[0] & 0x0f, 2);
        can.read(0, 0x88, &mut regs);

        // Moving on to the next mailbox is what releases this one. The firmware
        // never reads the timer at offset 8, so if a status read only added a
        // lock bit, mailbox 0 would never accept another frame.
        can.read(0, 0x90, &mut regs);

        // Polling mailbox 0 again, now that it is EMPTY, must leave it free:
        // holding the lock for a mailbox with no frame in it makes `receive`
        // skip the very box it wants to fill.
        can.read(0, 0x80, &mut regs);

        can.pending.push_back(Frame {
            unit: 0,
            id: 0x123,
            extended: false,
            data: "abcd".into(),
        });
        can.poll();
        assert_eq!(can.received, 2);
    }
}
