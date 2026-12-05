package piiscrub

import (
	"unicode/utf8"

	"github.com/future-agi/future-agi/fi-collector/pkg/piiscrub/recognize"
)

// UnscannableValue replaces text that could not be scanned in strict mode.
const UnscannableValue = recognize.UnscannableValue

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

// RequestBudget is shared only among caches of the same request. Its zero
// value is ready to use; MaskedValues reports a count without retaining text.
type RequestBudget = recognize.FindingBudget

// Cache holds the ScanText results of one batch for one project, so identical
// text is scanned once. Never share a Cache across projects or requests. A
// Cache is not safe for concurrent use. A nil *Cache scans without caching
// and applies only the per-value limits.
type Cache struct {
	results map[scanCacheKey]string
	budget  *RequestBudget
}

// NewCache returns an empty Cache with its own finding budget.
func NewCache() *Cache {
	return NewCacheWithBudget(new(RequestBudget))
}

// NewCacheWithBudget keeps cached text private to this cache while accounting
// for work across project walks that belong to the same request.
func NewCacheWithBudget(b *RequestBudget) *Cache {
	return &Cache{results: make(map[scanCacheKey]string), budget: b}
}

// maskIfExhausted admits a selected value before cache lookup or traversal.
// On refusal the caller must replace the value and stop processing it.
func (c *Cache) maskIfExhausted() bool {
	return c != nil && c.budget.MaskIfExhausted()
}

// Tests can replace the scan to inject failures.
var scanRedact func(text string) string

// ScanText returns text with every detected entity replaced by its token, as
// the backend's scrub_pii_in_string(text, strict=strict) does.
//
//   - When the request's finding budget is exhausted, remaining values become
//     UnscannableValue, even on a cache hit. A value that exceeds the finding
//     limits is never returned unscanned and its result is not cached.
//   - Otherwise empty text is returned as is.
//   - Text that is not valid UTF-8 (Python: UnicodeError) or longer than
//     ScanTextMaxRunes code points (Python: spaCy E088) becomes
//     UnscannableValue when strict, and is returned unchanged otherwise.
//   - A panic inside the scan is recovered: strict gives UnscannableValue,
//     best effort gives text unchanged. That result is not cached.
//
// The error is reserved and currently always nil. Neither the result of a
// strict failure nor any log carries the text.
func (c *Cache) ScanText(text string, strict bool) (string, error) {
	if c.maskIfExhausted() {
		return UnscannableValue, nil
	}
	if text == "" {
		return text, nil
	}
	var budget *RequestBudget
	key := scanCacheKey{text: text, strict: strict}
	if c != nil {
		if out, ok := c.results[key]; ok {
			return out, nil
		}
		if c.budget == nil {
			c.budget = new(RequestBudget)
		}
		budget = c.budget
	}
	out, cacheable := scanTextOnce(text, strict, budget)
	if c != nil && cacheable {
		if c.results == nil {
			c.results = make(map[scanCacheKey]string)
		}
		c.results[key] = out
	}
	return out, nil
}

// scanTextOnce scans text without caching failures or work refusals.
func scanTextOnce(text string, strict bool, budget *RequestBudget) (out string, cacheable bool) {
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
	if scanRedact != nil {
		return scanRedact(text), true
	}
	return budget.Redact(text)
}

// scanTooLong reports whether text has more than ScanTextMaxRunes code points.
func scanTooLong(text string) bool {
	return len(text) > ScanTextMaxRunes && utf8.RuneCountInString(text) > ScanTextMaxRunes
}
