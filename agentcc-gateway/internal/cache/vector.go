package cache

import (
	"hash/fnv"
	"math"
	"sort"
	"strings"
	"unicode"
)

// Vectorize generates a fixed-dimension vector from text using character n-gram hashing.
// Uses 3-grams and 4-grams hashed to buckets via FNV-1a, plus high-weight exact-token
// hashes for distinctive identifiers and numbers (so prompts differing only by an ID or
// digit like "R3GR-CLEAN" vs "R3GR-CLEAN7" separate cleanly), then L2-normalizes.
func Vectorize(text string, dims int) []float32 {
	if dims <= 0 {
		dims = 256
	}
	if text == "" {
		return make([]float32, dims)
	}

	// Capture distinctive identifier/numeric tokens before punctuation folding.
	distinctive := extractDistinctiveTokens(text)

	// Normalize text.
	text = normalize(text)

	vec := make([]float32, dims)

	// Extract and hash 3-grams and 4-grams.
	for n := 3; n <= 4; n++ {
		if len(text) < n {
			continue
		}
		for i := 0; i <= len(text)-n; i++ {
			gram := text[i : i+n]
			bucket := hashToBucket(gram, dims)
			vec[bucket] += 1.0
		}
	}

	// Weight distinctive identifier/numeric tokens strongly across independent buckets
	// so two prompts differing by an ID or digit do not collide semantically.
	for _, tok := range distinctive {
		for salt := range 4 {
			key := "id:" + string(rune('0'+salt)) + ":" + tok
			bucket := hashToBucket(key, dims)
			vec[bucket] += 6.0
		}
	}

	// L2 normalize.
	l2Normalize(vec)
	return vec
}

// DistinctiveTokenSignature returns a canonical signature of identifier-like and
// numeric tokens in text. Two prompts with different signatures must never match
// as a semantic cache hit.
func DistinctiveTokenSignature(text string) string {
	tokens := extractDistinctiveTokens(text)
	if len(tokens) == 0 {
		return ""
	}
	return strings.Join(tokens, "\x00")
}

// extractDistinctiveTokens returns sorted unique lowercase tokens that contain a
// digit or look like an identifier code (hyphen/underscore-joined uppercase/alphanumeric
// markers such as "R3GR-CLEAN" or "ORD_123").
func extractDistinctiveTokens(text string) []string {
	rawTokens := strings.FieldsFunc(text, func(r rune) bool {
		return !unicode.IsLetter(r) && !unicode.IsDigit(r) && r != '-' && r != '_'
	})
	if len(rawTokens) == 0 {
		return nil
	}
	seen := make(map[string]struct{}, len(rawTokens))
	var out []string
	for _, tok := range rawTokens {
		trimmed := strings.Trim(tok, "-_")
		if trimmed == "" {
			continue
		}
		if !isDistinctiveToken(trimmed) {
			continue
		}
		norm := strings.ToLower(trimmed)
		if _, exists := seen[norm]; !exists {
			seen[norm] = struct{}{}
			out = append(out, norm)
		}
	}
	sort.Strings(out)
	return out
}

func isDistinctiveToken(tok string) bool {
	hasDigit := false
	hasUpper := false
	hasLower := false
	hasHyphen := false
	hasUnderscore := false
	for _, r := range tok {
		switch {
		case unicode.IsDigit(r):
			hasDigit = true
		case unicode.IsUpper(r):
			hasUpper = true
		case unicode.IsLower(r):
			hasLower = true
		case r == '-':
			hasHyphen = true
		case r == '_':
			hasUnderscore = true
		}
	}
	// Any token with a digit (numbers, IDs, versions, dates, "R3GR-CLEAN7"),
	// an underscore identifier ("user_alice", "API_KEY"), or an all-caps
	// hyphenated code ("R3GR-CLEAN") is distinctive.
	return hasDigit || hasUnderscore || (hasHyphen && hasUpper && !hasLower)
}

// CosineSimilarity computes the cosine similarity between two vectors.
// Returns 0.0 if either vector is zero.
func CosineSimilarity(a, b []float32) float64 {
	if len(a) != len(b) || len(a) == 0 {
		return 0
	}

	var dot, normA, normB float64
	for i := range a {
		dot += float64(a[i]) * float64(b[i])
		normA += float64(a[i]) * float64(a[i])
		normB += float64(b[i]) * float64(b[i])
	}

	denom := math.Sqrt(normA) * math.Sqrt(normB)
	if denom == 0 {
		return 0
	}
	return dot / denom
}

func normalize(text string) string {
	text = strings.ToLower(text)
	var b strings.Builder
	b.Grow(len(text))
	prevSpace := false
	for _, r := range text {
		if unicode.IsLetter(r) || unicode.IsDigit(r) {
			b.WriteRune(r)
			prevSpace = false
		} else if !prevSpace {
			b.WriteByte(' ')
			prevSpace = true
		}
	}
	return strings.TrimSpace(b.String())
}

func hashToBucket(gram string, dims int) int {
	h := fnv.New32a()
	h.Write([]byte(gram))
	return int(h.Sum32()) % dims
}

func l2Normalize(vec []float32) {
	var sum float64
	for _, v := range vec {
		sum += float64(v) * float64(v)
	}
	norm := math.Sqrt(sum)
	if norm == 0 {
		return
	}
	for i := range vec {
		vec[i] = float32(float64(vec[i]) / norm)
	}
}
