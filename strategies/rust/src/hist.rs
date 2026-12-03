// SPDX-License-Identifier: MIT OR Apache-2.0

//! The histogram buckets protocol/PROTOCOL.md fixes: 1 ns wide below 16 ns,
//! then 16 to each power of 2.

/// How many buckets cover every `u64`.
pub const BUCKETS: usize = 16 + (64 - 4) * 16;

/// Return the bucket that `v` nanoseconds falls in.
pub fn bucket(v: u64) -> usize {
    if v < 16 {
        return v as usize;
    }
    // The position of the leading 1 bit: which power of 2 v is in.
    let k = 63 - v.leading_zeros() as usize;
    // Skip the 16 buckets of single nanoseconds, then 16 buckets for each
    // power of 2 below v's, then pick one of the 16 at v's.
    16 + (k - 4) * 16 + ((v >> (k - 4)) & 15) as usize
}

/// Return the lowest value in bucket `i`.
pub fn lower(i: usize) -> u64 {
    if i < 16 {
        return i as u64;
    }
    let (k, sub) = ((i - 16) / 16 + 4, (i - 16) % 16);
    (16 + sub as u64) << (k - 4)
}
