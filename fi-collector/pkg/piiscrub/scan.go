package piiscrub

import (
	"unicode/utf8"

	"github.com/future-agi/future-agi/fi-collector/pkg/piiscrub/recognize"
)

// UnscannableValue is what a value of a redacting project becomes when it can
// never be scanned: invalid UTF-8, longer than ScanTextMaxRunes, or a scan that
// failed. It is the backend scrubber's UNSCANNABLE_VALUE.
const UnscannableValue = "[REDACTED: could not be scanned]"

// ScanTextMaxRunes is the longest text, in code points, that ScanText scans.
// The backend scrubber's limit is spaCy's nlp.max_length (1,000,000 by
// default): a longer text raises spaCy error E088, which the strict scrubber
// turns into UnscannableValue.
const ScanTextMaxRunes = 1_000_000

// scanCacheKey keys one ScanText result.
type scanCacheKey struct {
	text   string
	strict bool
}

// Cache holds the ScanText results of one batch for one project, so identical
// text is scanned once. Never share a Cache across projects or requests. A
// Cache is not safe for concurrent use. A nil *Cache scans without caching.
type Cache struct {
	results map[scanCacheKey]string
}

// NewCache returns an empty Cache.
func NewCache() *Cache {
	return &Cache{results: make(map[scanCacheKey]string)}
}

// scanRedact finds and replaces the entities in valid, in-limit text. Tests
// replace it to inject failures.
var scanRedact = func(text string) string {
	findings := recognize.Analyze(text)
	if len(findings) == 0 {
		return text
	}
	return recognize.Anonymize(text, findings)
}

// ScanText returns text with every detected entity replaced by its token, as
// the backend's scrub_pii_in_string(text, strict=strict) does.
//
//   - Empty text is returned as is.
//   - Text that is not valid UTF-8 (Python: UnicodeError) or longer than
//     ScanTextMaxRunes code points (Python: spaCy E088) becomes
//     UnscannableValue when strict, and is returned unchanged otherwise.
//   - A panic inside the scan is recovered: strict gives UnscannableValue,
//     best effort gives text unchanged. That result is not cached.
//
// The error is reserved and currently always nil. Neither the result of a
// failure nor any log carries the text.
func (c *Cache) ScanText(text string, strict bool) (string, error) {
	if text == "" {
		return text, nil
	}
	key := scanCacheKey{text: text, strict: strict}
	if c != nil {
		if out, ok := c.results[key]; ok {
			return out, nil
		}
	}
	out, cacheable := scanTextOnce(text, strict)
	if c != nil && cacheable {
		if c.results == nil {
			c.results = make(map[scanCacheKey]string)
		}
		c.results[key] = out
	}
	return out, nil
}

// scanTextOnce scans text without the cache. cacheable is false when the scan
// panicked, as Python never caches a failure.
func scanTextOnce(text string, strict bool) (out string, cacheable bool) {
	if !utf8.ValidString(text) || scanTooLong(text) {
		if strict {
			return UnscannableValue, true
		}
		return text, true
	}
	defer func() {
		if recover() != nil {
			cacheable = false
			if strict {
				out = UnscannableValue
			} else {
				out = text
			}
		}
	}()
	return scanRedact(text), true
}

// scanTooLong reports whether text has more than ScanTextMaxRunes code points.
func scanTooLong(text string) bool {
	return len(text) > ScanTextMaxRunes && utf8.RuneCountInString(text) > ScanTextMaxRunes
}
