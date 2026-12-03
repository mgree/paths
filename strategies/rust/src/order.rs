// SPDX-License-Identifier: MIT OR Apache-2.0

//! The generator and the shuffle protocol/PROTOCOL.md fixes, so that every
//! driver makes the same calls in the same order for the same seed.

/// The splitmix64 generator.
pub struct SplitMix64(u64);

impl SplitMix64 {
    pub fn new(seed: u64) -> Self {
        SplitMix64(seed)
    }

    fn next(&mut self) -> u64 {
        self.0 = self.0.wrapping_add(0x9E37_79B9_7F4A_7C15);
        let mut z = self.0;
        z = (z ^ (z >> 30)).wrapping_mul(0xBF58_476D_1CE4_E5B9);
        z = (z ^ (z >> 27)).wrapping_mul(0x94D0_49BB_1331_11EB);
        z ^ (z >> 31)
    }

    /// Shuffle `v` in place with Fisher-Yates.
    pub fn shuffle<T>(&mut self, v: &mut [T]) {
        for i in (1..v.len()).rev() {
            // The remainder is at most i, so it fits in a usize.
            let j = usize::try_from(self.next() % (i as u64 + 1)).unwrap_or(i);
            v.swap(i, j);
        }
    }
}
