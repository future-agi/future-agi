package cache

import (
	"crypto/sha256"
	"encoding/hex"
	"math"
	"math/rand/v2"
	"strings"
	"unicode"
	"unicode/utf8"
)

// textTokenPayloadKey is the payload/metadata/property name the vector-store
// backends store TextToken under and filter on. Its name is older than its
// content; it is kept so that existing collections need no schema change.
const textTokenPayloadKey = "cache_entity_sig"

// TextToken identifies a prompt text up to the differences normalizeText
// ignores: two texts match exactly when their tokens are equal. It is fixed-length
// and alphanumeric, so equality filters stay exact on vector stores that
// word-tokenize text fields.
func TextToken(text string) string {
	sum := sha256.Sum256([]byte(normalizeText(text)))
	return "t" + hex.EncodeToString(sum[:16])
}

// normalizeText removes the differences that do not make another question:
// letter case, runs of spaces, spaces at either end, and one '.', ',', ';' or
// ':' that ends a word. A mark ends a word only straight after a letter or a
// digit and before whitespace or the end, so "1.5", "x <. y", "': '", "dir/.."
// and "args..." keep theirs. Everything else counts, line breaks included.
func normalizeText(text string) string {
	text = strings.ToLower(text)
	var b strings.Builder
	b.Grow(len(text))
	prev := ' ' // the last rune kept
	for i, r := range text {
		switch r {
		case ' ':
			if prev == ' ' {
				continue
			}
		case '.', ',', ';', ':':
			if next, size := utf8.DecodeRuneInString(text[i+1:]); isWordRune(prev) && (size == 0 || unicode.IsSpace(next)) {
				continue
			}
		}
		b.WriteRune(r)
		prev = r
	}
	return strings.TrimSuffix(b.String(), " ")
}

func isWordRune(r rune) bool {
	return unicode.IsLetter(r) || unicode.IsDigit(r) || unicode.IsMark(r)
}

// tokenVector is a unit vector derived from a TextToken, for vector stores,
// which cannot store or search an entry without one. Equal tokens have equal
// vectors, so the entry a search filters for is also its nearest neighbour.
// Distances between different tokens mean nothing.
func tokenVector(token string, dims int) []float32 {
	rng := rand.New(rand.NewChaCha8(sha256.Sum256([]byte(token))))
	vec := make([]float32, dims)
	var sum float64
	for i := range vec {
		v := rng.Float64()*2 - 1
		vec[i] = float32(v)
		sum += v * v
	}
	norm := float32(math.Sqrt(sum))
	for i := range vec {
		vec[i] /= norm
	}
	return vec
}
