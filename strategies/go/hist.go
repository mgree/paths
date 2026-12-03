// SPDX-License-Identifier: MIT OR Apache-2.0

package main

import "math/bits"

// The histogram's buckets are the protocol's: below 16 ns each is 1 ns wide,
// and within [2^k, 2^(k+1)) for k >= 4 there are 16, each 2^(k-4) ns wide.
const buckets = 16 + (64-4)*16

// bucket returns the index of the bucket that holds v nanoseconds.
func bucket(v uint64) int {
	if v < 16 {
		return int(v)
	}
	k := bits.Len64(v) - 1
	return 16 + (k-4)*16 + int(v>>(k-4)&15)
}

// lower returns the lower bound of bucket i, in nanoseconds.
func lower(i int) uint64 {
	if i < 16 {
		return uint64(i)
	}
	k, sub := (i-16)/16+4, (i-16)%16
	return uint64(16+sub) << (k - 4)
}
