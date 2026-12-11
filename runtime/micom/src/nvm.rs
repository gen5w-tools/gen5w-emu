use anyhow::{Result, ensure};

pub const SIZE: usize = 0x8000;
const MIRROR_SIZE: usize = 0x1a8;
const BUILD_STAMP: &[u8; 11] = b"Feb 21 2025";
const PART_NUMBER: &[u8; 13] = b"96560CV080   ";
const MAX_UNIT_SERIAL: u32 = 99_999;

/// Configuration for the factory NVM records.
///
/// This is a fresh, synthetic identity, not a captured unit's factory data.
/// Runtime writes remain in memory and are discarded with the emulator process.
#[derive(Clone, Copy, Debug)]
pub struct Config {
    pub unit_serial: u32,
    pub mode: u8,
}

impl Default for Config {
    fn default() -> Self {
        Self {
            unit_serial: 1,
            mode: 1,
        }
    }
}

impl Config {
    pub fn validate(self) -> Result<Self> {
        ensure!(
            self.unit_serial <= MAX_UNIT_SERIAL,
            "NVM unit serial must be between 0 and {MAX_UNIT_SERIAL}"
        );
        ensure!(self.mode <= 1, "NVM mode must be 0 or 1");
        Ok(self)
    }

    pub fn image(self) -> Box<[u8]> {
        assert!(
            self.unit_serial <= MAX_UNIT_SERIAL && self.mode <= 1,
            "invalid NVM configuration"
        );
        let mut bytes = vec![0; SIZE].into_boxed_slice();

        // default variant. The first two bytes and build stamp
        // must agree with the firmware's compatibility check at startup.
        bytes[..20].copy_from_slice(&[
            0xbd, 0x06, 0x00, 0x00, 0xe2, 0x00, 0x10, 0x82, 0x00, 0x00, b'e', b'n', b'N', b'Z',
            0x00, 0x00, 0x00, 0x00, 0x00, 0x00,
        ]);

        let mirror = self.mirror();
        bytes[0x100..0x100 + MIRROR_SIZE].copy_from_slice(&mirror);
        bytes[0x300..0x300 + MIRROR_SIZE].copy_from_slice(&mirror);

        bytes[0x750..0x757].copy_from_slice(&[0x22, 0x2e, 0x23, 0x01, 0x03, 0x05, 0x05]);

        // The protocol exposes this record as 6 + 32 bytes. Its printable
        // portion is a nine-byte release ID, a space, and a ten-byte unit ID.
        let serial = format!("250221A08 GEN5W{:05}", self.unit_serial);
        debug_assert_eq!(serial.len(), 20);
        bytes[0x760..0x760 + serial.len()].copy_from_slice(serial.as_bytes());
        bytes[0x7b0..0x7bd].copy_from_slice(PART_NUMBER);
        bytes[0x7c5..0x7c8].copy_from_slice(&[0x12, 0x34, self.mode]);
        bytes
    }

    fn mirror(self) -> [u8; MIRROR_SIZE] {
        let mut mirror = [0; MIRROR_SIZE];
        put(
            &mut mirror,
            0x00,
            &[
                0x02, 0x00, 0x22, 0x2e, 0x01, 0x00, 0x02, 0x12, 0x03, 0x00, 0x00, 0x01,
            ],
        );
        put(&mut mirror, 0xa0, &0x012du16.to_be_bytes());
        put(&mut mirror, 0xa2, &0x0102u16.to_be_bytes());
        put(&mut mirror, 0xa4, &0x1400u16.to_be_bytes());
        put(&mut mirror, 0xa6, &[0x02, 0x02, 0x22, 0x2e, 0x02, 0x12]);
        put(
            &mut mirror,
            0xad,
            &[0x01, 30, 10, 10, 10, 10, 10, 0x02, 0x01, 0x01],
        );
        put(&mut mirror, 0xb8, &[0x05, 0x05, 0x01, 0x01, 0x01]);
        put(&mut mirror, 0xc1, &[0x01, 0x02]);
        put(&mut mirror, 0xc7, &[0x02]);
        put(&mut mirror, 0xda, &[0x02]);
        put(&mut mirror, 0xde, &0x222eu16.to_be_bytes());
        put(
            &mut mirror,
            0xe4,
            &[0x01, 0x00, 0x02, 0x01, 0x2d, 0x00, 0x01],
        );
        put(&mut mirror, 0xee, &[0x02]);
        put(&mut mirror, 0xfc, &[20, 0x01]);
        put(
            &mut mirror,
            0x10d,
            &[0x01, 0x02, 0x02, 0x04, 0x02, 0x11, 0x02, 0x02, 0x02, 0x01],
        );
        put(&mut mirror, 0x11a, &[0x03]);
        put(&mut mirror, 0x128, &[0x01, 0x02, 0x00, 0x01]);
        put(&mut mirror, 0x12f, &[0x01, 0x01]);
        put(&mut mirror, 0x13a, &[0x03]);
        put(&mut mirror, 0x13f, &[0x0a, 0x0a, 0x0a, 0x41]);
        put(&mut mirror, 0x144, &200u16.to_be_bytes());
        put(&mut mirror, 0x14c, &[0x02, 0x00, 0x01, 0x01]);
        put(&mut mirror, 0x153, &[0x01, 0x00, 0x01, 0x00, 0x0f, 0x01]);
        put(&mut mirror, 0x15a, &[0x0f, 0x03, 0x00, 0x05, 0x05]);
        put(&mut mirror, 0x161, &[0x01]);
        put(&mut mirror, 0x16a, &[0x01, 0x00, 0x02]);

        // Three big-endian fields hold 8 characters, one padding byte, then
        // the remaining 3 characters. Contiguous ASCII fails tcc803x validation.
        put(&mut mirror, 0x178, &BUILD_STAMP[..8]);
        put(&mut mirror, 0x181, &BUILD_STAMP[8..]);
        put(&mut mirror, 0x186, &50u16.to_be_bytes());
        put(&mut mirror, 0x188, &[0x01, 0x02]);
        put(&mut mirror, 0x18e, &[0x04, 0xab]);
        put(&mut mirror, 0x190, &100u16.to_be_bytes());
        put(&mut mirror, 0x192, &100u16.to_be_bytes());
        put(&mut mirror, 0x195, &[0x01]);
        put(&mut mirror, 0x196, &100u16.to_be_bytes());
        put(&mut mirror, 0x198, &500u16.to_be_bytes());
        put(&mut mirror, 0x19a, &[0x01, 0x02]);
        put(&mut mirror, 0x1a6, &[0x0a]);
        mirror
    }
}

fn put(destination: &mut [u8], offset: usize, data: &[u8]) {
    destination[offset..offset + data.len()].copy_from_slice(data);
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn fresh_image_has_matching_identity_and_mirrors() {
        let config = Config {
            unit_serial: 42,
            mode: 0,
        };
        let image = config.image();
        assert_eq!(image.len(), SIZE);
        assert_eq!(&image[..2], &[0xbd, 0x06]);
        assert_eq!(&image[0x100..0x1a8], &image[0x300..0x3a8]);
        assert_eq!(&image[0x1a0..0x1a4], &[0x01, 0x2d, 0x01, 0x02]);
        assert_eq!(&image[0x1a4..0x1a6], &[0x14, 0x00]);
        assert_eq!(&image[0x278..0x280], &BUILD_STAMP[..8]);
        assert_eq!(image[0x280], 0);
        assert_eq!(&image[0x281..0x284], &BUILD_STAMP[8..]);
        assert_eq!(&image[0x760..0x774], b"250221A08 GEN5W00042");
        assert_eq!(&image[0x7b0..0x7bd], PART_NUMBER);
        assert_eq!(&image[0x7c5..0x7c8], &[0x12, 0x34, 0x00]);
        assert!(image[0x500..0x6a8].iter().all(|&byte| byte == 0));
        assert!(image[0x800..].iter().all(|&byte| byte == 0));
    }

    #[test]
    fn identity_configuration_is_bounded() {
        assert!(
            Config {
                unit_serial: MAX_UNIT_SERIAL + 1,
                mode: 1
            }
            .validate()
            .is_err()
        );
        assert!(
            Config {
                unit_serial: 1,
                mode: 2
            }
            .validate()
            .is_err()
        );
        assert!(Config::default().validate().is_ok());
    }
}
