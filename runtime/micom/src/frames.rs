//! MICOM<->tcc803x link frame codec: `ff | hdr[4] | cmd | len[2 BE] | payload | checksum`.
//!
//! Ported from the gen5w-emus MICOM deep-dive (`micom/replay/frames.py`,
//! go-micomd `frame.go`). `len` counts payload bytes plus one, and the XOR of
//! every byte from the header through the checksum is `0xFF` — equivalently,
//! the XOR of the whole frame including the leading `0xFF` is zero.
//!
//! Known tcc803x vectors (see `README.md` protocol coverage and
//! `runtime/qemu/hw/arm/gen5w-micom-protocol.h`):
//!
//! * Android startup request: `ff 8a 01 01 01 01 00 01 74`
//! * Android Welcome `0x01fb` request: `ff 8a 01 01 01 fb 00 02 01 8c`
//! * Virtual-cluster Welcome start: `ff 4d c3 00 cd 01 00 02 01 be`
//!
//! The pre-link `bsp` identity (8 raw bytes, XOR zero) is a separate raw
//! send, not an `ff` frame — the decoder counts non-`ff` bytes as dropped,
//! same as the reference.

use anyhow::{Result, ensure};
use std::collections::VecDeque;

pub const MAX_PAYLOAD: usize = 512;

pub const WELCOME_REQUEST: &[u8] = &[
    0xff, 0x8a, 0x01, 0x01, 0x01, 0xfb, 0x00, 0x02, 0x01, 0x8c,
];
pub const WELCOME_RESPONSE: &[u8] = &[
    0xff, 0x4d, 0xc3, 0x00, 0xcd, 0x01, 0x00, 0x02, 0x01, 0xbe,
];
pub const STARTUP_REQUEST: &[u8] = &[
    0xff, 0x8a, 0x01, 0x01, 0x01, 0x01, 0x00, 0x01, 0x74,
];

#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Frame {
    pub header: [u8; 4],
    pub command: u8,
    pub payload: Vec<u8>,
}

/// XOR-reduction checksum complement: `(~xor) & 0xFF`.
pub fn checksum(data: &[u8]) -> u8 {
    !data.iter().fold(0u8, |x, &b| x ^ b)
}

/// Encode one frame. `len` is `payload.len() + 1` as big-endian u16.
pub fn encode(header: &[u8; 4], command: u8, payload: &[u8]) -> Result<Vec<u8>> {
    ensure!(payload.len() <= MAX_PAYLOAD, "payload too long: {}", payload.len());
    let length = payload.len() + 1;
    let mut out = Vec::with_capacity(8 + payload.len() + 1);
    out.push(0xff);
    out.extend_from_slice(header);
    out.push(command);
    out.push((length >> 8) as u8);
    out.push((length & 0xff) as u8);
    out.extend_from_slice(payload);
    let sum = checksum(&out[1..]);
    out.push(sum);
    Ok(out)
}

/// Incremental `ff`-frame decoder with resync, mirroring the reference.
///
/// [`Decoder::feed`] appends bytes and returns the frames completed by them.
/// Bytes that cannot start or complete a valid frame are counted in
/// [`Decoder::dropped`]: leading non-`ff` bytes, impossible lengths, and
/// checksum failures (which resync one byte past the failed `ff`, preserving
/// a possible frame start inside a malformed candidate).
#[derive(Default)]
pub struct Decoder {
    buf: VecDeque<u8>,
    pub dropped: usize,
}

impl Decoder {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn feed(&mut self, data: &[u8]) -> Vec<Frame> {
        self.buf.extend(data);
        let mut frames = Vec::new();
        loop {
            let start = match self.buf.iter().position(|&b| b == 0xff) {
                Some(index) => index,
                None => {
                    self.dropped += self.buf.len();
                    self.buf.clear();
                    return frames;
                }
            };
            self.dropped += start;
            self.buf.drain(..start);
            if self.buf.len() < 8 {
                return frames;
            }
            let n = usize::from(self.buf[6]) * 256 + usize::from(self.buf[7]);
            if n < 1 || n > MAX_PAYLOAD + 1 {
                self.dropped += 1;
                self.buf.pop_front();
                continue;
            }
            let total = 8 + n;
            if self.buf.len() < total {
                return frames;
            }
            let body: Vec<u8> = self.buf.range(1..total - 1).copied().collect();
            if checksum(&body) != self.buf[total - 1] {
                self.dropped += 1;
                self.buf.pop_front();
                continue;
            }
            let header: [u8; 4] = [self.buf[1], self.buf[2], self.buf[3], self.buf[4]];
            let command = self.buf[5];
            let payload: Vec<u8> = self.buf.range(8..total - 1).copied().collect();
            frames.push(Frame { header, command, payload });
            self.buf.drain(..total);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn xor_all(wire: &[u8]) -> u8 {
        wire.iter().fold(0u8, |x, &b| x ^ b)
    }

    #[test]
    fn known_vectors_encode_and_decode() {
        let cases: [([u8; 4], u8, &[u8], &[u8]); 3] = [
            ([0x8a, 0x01, 0x01, 0x01], 0x01, &[], STARTUP_REQUEST),
            ([0x8a, 0x01, 0x01, 0x01], 0xfb, &[0x01], WELCOME_REQUEST),
            ([0x4d, 0xc3, 0x00, 0xcd], 0x01, &[0x01], WELCOME_RESPONSE),
        ];
        for (header, command, payload, wire) in cases {
            assert_eq!(encode(&header, command, payload).unwrap(), wire);
            assert_eq!(xor_all(wire), 0);
            let mut decoder = Decoder::new();
            assert_eq!(
                decoder.feed(wire),
                [Frame { header, command, payload: payload.to_vec() }]
            );
            assert_eq!(decoder.dropped, 0);
        }
    }

    #[test]
    fn split_feed_yields_one_frame_at_end() {
        for split in 0..WELCOME_REQUEST.len() {
            let mut decoder = Decoder::new();
            assert!(decoder.feed(&WELCOME_REQUEST[..split]).is_empty());
            assert_eq!(
                decoder.feed(&WELCOME_REQUEST[split..]),
                [Frame {
                    header: [0x8a, 0x01, 0x01, 0x01],
                    command: 0xfb,
                    payload: vec![0x01],
                }]
            );
        }
    }

    #[test]
    fn bad_checksum_resyncs_onto_valid_frame() {
        let mut bad = WELCOME_REQUEST.to_vec();
        let last = bad.len() - 1;
        bad[last] ^= 0x01;
        let mut stream = bad;
        stream.extend_from_slice(WELCOME_REQUEST);
        let mut decoder = Decoder::new();
        assert_eq!(
            decoder.feed(&stream),
            [Frame {
                header: [0x8a, 0x01, 0x01, 0x01],
                command: 0xfb,
                payload: vec![0x01],
            }]
        );
        assert!(decoder.dropped > 0);
    }

    #[test]
    fn leading_noise_is_dropped() {
        let mut decoder = Decoder::new();
        let mut stream = vec![0x42, 0x00];
        stream.extend_from_slice(STARTUP_REQUEST);
        assert_eq!(
            decoder.feed(&stream),
            [Frame { header: [0x8a, 0x01, 0x01, 0x01], command: 0x01, payload: vec![] }]
        );
        assert_eq!(decoder.dropped, 2);
    }

    #[test]
    fn bsp_identity_is_not_an_ff_frame() {
        // The pre-link 8-byte `bsp` send stays visible to callers that check
        // for it, but the `ff` decoder treats it as noise.
        let bsp = [0x62, 0x73, 0x70, 0xcc, 0x01, 0x88, 0x00, 0x24];
        assert_eq!(xor_all(&bsp), 0);
        let mut decoder = Decoder::new();
        assert!(decoder.feed(&bsp).is_empty());
        assert_eq!(decoder.dropped, bsp.len());
    }
}
