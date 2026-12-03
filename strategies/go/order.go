// SPDX-License-Identifier: MIT OR Apache-2.0

package main

import "math/rand/v2"

// splitMix64 is the generator protocol/PROTOCOL.md specifies, so that every
// driver orders its requests the same way for the same seed. Its Uint64
// method, the protocol's next, makes it a rand.Source.
type splitMix64 uint64

var _ rand.Source = (*splitMix64)(nil)

func (s *splitMix64) Uint64() uint64 {
	*s += 0x9E3779B97F4A7C15
	z := uint64(*s)
	z = (z ^ (z >> 30)) * 0xBF58476D1CE4E5B9
	z = (z ^ (z >> 27)) * 0x94D049BB133111EB
	return z ^ (z >> 31)
}

// shuffle is the protocol's Fisher-Yates shuffle, which draws j as
// Uint64() mod (i+1). rand.Shuffle draws j in another way, so it would put the
// requests in a different order.
func (s *splitMix64) shuffle(x []string) {
	for i := len(x) - 1; i > 0; i-- {
		j := s.Uint64() % uint64(i+1)
		x[i], x[j] = x[j], x[i]
	}
}
