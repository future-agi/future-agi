package recognize

import (
	"bytes"
	"crypto/sha256"
	"math/big"
	"regexp"
	"strings"
)

// CryptoRecognizer, pattern "Crypto (Medium)", score 0.5, run with IGNORECASE,
// validated by Base58Check or Bech32/Bech32m (a valid match scores 1.0, an
// invalid one is dropped):
//
//	(bc1|[13])[a-zA-HJ-NP-Z0-9]{25,59}
//
// The pattern has no word boundaries and no lookarounds, so it ports as is.
// The greedy tail is never retried shorter: a match that fails validation is
// dropped and the scan resumes at its end. Under case folding the class also
// takes I, O, U+017F (long s) and U+212A (Kelvin sign), in Python and in Go.
var cryptoRE = regexp.MustCompile(`(?i)(?:bc1|[13])[a-zA-HJ-NP-Z0-9]{25,59}`)

func findCrypto(text string, out []Finding) []Finding {
	for _, m := range cryptoRE.FindAllStringIndex(text, -1) {
		if cryptoValid(text[m[0]:m[1]]) {
			out = append(out, Finding{Entity: EntityCrypto, Start: m[0], End: m[1], Score: 1})
		}
	}
	return out
}

// cryptoValid is validate_result.
func cryptoValid(match string) bool {
	switch {
	case strings.HasPrefix(match, "1") || strings.HasPrefix(match, "3"):
		decoded, ok := decodeBase58(match)
		if !ok || len(decoded) < 4 {
			// A short decode never equals a four-byte checksum.
			return false
		}
		payload, check := decoded[:len(decoded)-4], decoded[len(decoded)-4:]
		first := sha256.Sum256(payload)
		second := sha256.Sum256(first[:])
		return bytes.Equal(second[:4], check)
	case strings.HasPrefix(match, "bc1"):
		return bech32Valid(match)
	default:
		return false
	}
}

const base58Alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"

// decodeBase58 is __decode_base58 over the UTF-8 bytes of s: leading "1"
// bytes become leading zero bytes, the rest is a base-58 number written in
// the fewest big-endian bytes. A byte outside the alphabet is the ValueError
// path (false).
func decodeBase58(s string) ([]byte, bool) {
	rest := strings.TrimLeft(s, "1")
	zeros := len(s) - len(rest)
	n := new(big.Int)
	radix := big.NewInt(58)
	digit := new(big.Int)
	for i := 0; i < len(rest); i++ {
		d := strings.IndexByte(base58Alphabet, rest[i])
		if d < 0 {
			return nil, false
		}
		n.Mul(n, radix)
		n.Add(n, digit.SetInt64(int64(d)))
	}
	out := make([]byte, zeros, zeros+len(rest))
	return append(out, n.Bytes()...), true
}

const (
	bech32Charset = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
	bech32Const   = 1
	bech32mConst  = 0x2BC830A3
)

// bech32Valid is validate_bech32_address (bech32_decode plus the checksum,
// accepting the Bech32 and Bech32m constants). The generator constants are
// those of BIP-173.
func bech32Valid(s string) bool {
	hasLower, hasUpper := false, false
	for _, r := range s {
		if r < 33 || r > 126 {
			return false
		}
		if 'a' <= r && r <= 'z' {
			hasLower = true
		}
		if 'A' <= r && r <= 'Z' {
			hasUpper = true
		}
	}
	if hasLower && hasUpper {
		return false
	}
	s = strings.ToLower(s)
	pos := strings.LastIndexByte(s, '1')
	if pos < 1 || pos+7 > len(s) || len(s) > 90 {
		return false
	}
	hrp := s[:pos]
	values := make([]uint32, 0, 2*len(hrp)+1+len(s)-pos-1)
	for i := 0; i < len(hrp); i++ {
		values = append(values, uint32(hrp[i])>>5)
	}
	values = append(values, 0)
	for i := 0; i < len(hrp); i++ {
		values = append(values, uint32(hrp[i])&31)
	}
	for i := pos + 1; i < len(s); i++ {
		d := strings.IndexByte(bech32Charset, s[i])
		if d < 0 {
			return false
		}
		values = append(values, uint32(d))
	}
	c := bech32Polymod(values)
	return c == bech32Const || c == bech32mConst
}

func bech32Polymod(values []uint32) uint32 {
	generator := [5]uint32{0x3B6A57B2, 0x26508E6D, 0x1EA119FA, 0x3D4233DD, 0x2A1462B3}
	chk := uint32(1)
	for _, v := range values {
		top := chk >> 25
		chk = (chk&0x1FFFFFF)<<5 ^ v
		for i := 0; i < 5; i++ {
			if (top>>i)&1 == 1 {
				chk ^= generator[i]
			}
		}
	}
	return chk
}
