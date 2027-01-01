package piiscrub

import (
	"strings"
	"unicode/utf8"

	"github.com/future-agi/future-agi/fi-collector/pkg/piiscrub/recognize"
)

// UnscannableValue replaces text refused by a scan limit or strict scan failure.
const UnscannableValue = recognize.UnscannableValue

// ScanTextMaxRunes is the longest text, in code points, that ScanText scans.
// The backend scrubber's limit is spaCy's nlp.max_length (1,000,000 by
// default): a longer text raises spaCy error E088, which the strict scrubber
// turns into UnscannableValue.
const ScanTextMaxRunes = 1_000_000

type scanMode uint8

const (
	scanContent scanMode = iota
	scanID
	scanIDContentPhones // declared phones and leaves of structured IDs
	scanMetadataName    // flattened user.metadata.* suffixes and top-level user.metadata keys
	scanNoPhones        // identifier tokens without the unvalidated phone matcher
	scanModeCount
)

// Detection boundaries and replacement tokens are part of the cache key.
type scanCacheKey struct {
	text   string
	strict bool
	mode   scanMode
}

// Limit both map growth for short labels and key text for long leaves. The
// byte limit accommodates distinct text up to the default ingest body size.
const (
	maxCacheEntries  = 65_536
	maxCacheKeyBytes = 16 << 20
)

// RequestBudget shares finding work and cache capacity, never results, among
// project caches in one export attempt. Together they may retain up to 65,536
// entries and 16 MiB of key text. Cache.Done returns a finished project's
// unspent reserve. The zero value supports a single project.
type RequestBudget struct {
	findings      recognize.RequestBudget
	cacheEntries  int
	cacheKeyBytes int
}

// NewRequestBudget reserves a minimum for each distinct redacting project
// and shares the remaining candidate allowance.
func NewRequestBudget(projects int) *RequestBudget {
	b := new(RequestBudget)
	b.ReserveProjects(projects)
	return b
}

// ReserveProjects redivides the remaining finding work, not cache capacity.
func (b *RequestBudget) ReserveProjects(projects int) { b.findings.ReserveProjects(projects) }

// Project assigns a finding share. A nil request gives a standalone budget.
func (b *RequestBudget) Project() *recognize.FindingBudget {
	if b == nil {
		return new(recognize.FindingBudget)
	}
	return b.findings.Project()
}

// reserveKey charges one insertion after scanning. Cache hits cost nothing.
func (b *RequestBudget) reserveKey(n int) bool {
	if b.cacheEntries >= maxCacheEntries || n > maxCacheKeyBytes-b.cacheKeyBytes {
		return false
	}
	b.cacheEntries++
	b.cacheKeyBytes += n
	return true
}

// PhoneMatcher selects the phone recognizer (see recognize.PhoneMatcher).
type PhoneMatcher = recognize.PhoneMatcher

// The phone recognizers. PhoneSuperset is the default and the zero value;
// PhoneParity runs only when the operator selects it.
const (
	PhoneSuperset = recognize.PhoneSuperset
	PhoneParity   = recognize.PhoneParity
)

// Cache holds ScanText results for one project while request capacity allows.
// Misses are always scanned. Never share a Cache across projects or requests. A
// Cache is not safe for concurrent use. A nil *Cache scans without caching
// and applies only the per-value limits. A Cache keeps one phone recognizer
// for its lifetime, as its cached results depend on it; a nil or zero Cache
// uses PhoneSuperset.
type Cache struct {
	sign     IDTokenSigner
	results  map[scanCacheKey]string
	capped   map[scanCacheKey]struct{} // ValueLimit depends on scan mode, not strict
	request  *RequestBudget
	budget   *recognize.FindingBudget
	phone    PhoneMatcher
	hideIO   bool // the project's redaction mode is hide_io
	byBudget int
	byCap    int
}

// NewCache returns an empty Cache with its own finding budget.
func NewCache() *Cache {
	return NewCacheWithBudget(nil)
}

// NewCacheWithBudget takes one project's share. Reuse the returned Cache for
// all resource groups of that project. A nil budget gives it the full cap.
// It uses PhoneSuperset.
func NewCacheWithBudget(b *RequestBudget) *Cache {
	if b == nil {
		b = new(RequestBudget)
	}
	return &Cache{request: b, budget: b.Project()}
}

// NewCacheWithPhoneMatcher is NewCacheWithBudget with the given phone
// recognizer. The receiver passes the process's FI_PII_PHONE_MATCHER choice.
func NewCacheWithPhoneMatcher(b *RequestBudget, phone PhoneMatcher) *Cache {
	c := NewCacheWithBudget(b)
	c.phone = phone
	return c
}

// Done returns this project's unspent reserve to the request's shared pool.
// Call it after the project's last resource group in the attempt. Cached
// results stay usable; a later miss draws only from the pool. Calling Done
// again, or on a nil or zero Cache, has no effect.
func (c *Cache) Done() {
	if c != nil {
		c.budget.Release()
	}
}

// MaskedByBudget counts values masked due to this project's request budget.
func (c *Cache) MaskedByBudget() int { return c.byBudget }

// MaskedByCap counts values masked due to the per-value candidate cap.
func (c *Cache) MaskedByCap() int { return c.byCap }

// Tests can replace the scan to inject failures.
var scanRedact func(text string) string

// ScanText returns text with every detected entity replaced by its token, as
// the backend's scrub_pii_in_string(text, strict=strict) does.
//
//   - Cache hits reuse the scanned result, including after budget exhaustion.
//     Empty and candidate-free text needs no finding budget. Any candidate
//     beyond a finding limit masks the entire leaf. A per-value refusal can
//     be cached; a request-budget refusal depends on remaining work and is not.
//   - Text longer than ScanTextMaxRunes code points (Python: spaCy E088)
//     becomes UnscannableValue in either mode. Within that bound, invalid
//     UTF-8 (Python: UnicodeError) is masked in strict mode only.
//   - A panic inside the scan is recovered: strict gives UnscannableValue,
//     best effort gives text unchanged. That result is not cached.
//
// The error is reserved and currently always nil. Neither the result of a
// strict failure nor any log carries the text.
func (c *Cache) ScanText(text string, strict bool) (string, error) {
	return c.scanText(text, strict, scanContent)
}

func (c *Cache) scanTextWithoutPhones(text string, strict bool) (string, error) {
	return c.scanText(text, strict, scanNoPhones)
}

func (c *Cache) scanText(text string, strict bool, mode scanMode) (string, error) {
	if text == "" {
		return text, nil
	}
	var budget *recognize.FindingBudget
	var sign IDTokenSigner
	var phone PhoneMatcher
	key := scanCacheKey{text: text, strict: strict, mode: mode}
	capKey := scanCacheKey{text: text, mode: mode}
	if c != nil {
		if out, ok := c.results[key]; ok {
			return out, nil
		}
		if _, ok := c.capped[capKey]; ok {
			c.byCap++ // count masked occurrences, not scans
			return UnscannableValue, nil
		}
		if c.budget == nil {
			*c = *NewCache() // initialize a zero-value Cache
		}
		budget, sign, phone = c.budget, c.sign, c.phone
	}
	out, cacheable, limit := scanTextOnce(text, strict, mode, budget, sign, phone)
	if c != nil {
		switch limit {
		case recognize.RequestLimit:
			c.byBudget++
		case recognize.ValueLimit:
			c.byCap++
			// Reaching the per-value limit charges that many candidates, so an
			// attempt records only a few such values. A parity try-limit mask
			// charges nothing but needs a text of about 130 KB or more, so the
			// body size bounds those. Keep them even when the cache is full, so
			// a repeat is masked without being scanned again.
			if c.capped == nil {
				c.capped = make(map[scanCacheKey]struct{})
			}
			capKey.text = strings.Clone(text)
			c.capped[capKey] = struct{}{}
		}
		if cacheable && c.request.reserveKey(len(text)) {
			if c.results == nil {
				c.results = make(map[scanCacheKey]string)
			}
			// Clone so a key cut from a larger value retains only its own bytes,
			// and share the copy when the result is the text unchanged.
			key.text = strings.Clone(text)
			if out == text {
				out = key.text
			}
			c.results[key] = out
		}
	}
	return out, nil
}

// scanTextOnce reports whether the result belongs in the mode-specific cache.
// ScanText caches the per-value limit separately for each detection purpose.
func scanTextOnce(text string, strict bool, mode scanMode, budget *recognize.FindingBudget, sign IDTokenSigner, phone PhoneMatcher) (out string, cacheable bool, limit recognize.Limit) {
	if scanTooLong(text) {
		return UnscannableValue, true, recognize.WithinLimits
	}
	if !utf8.ValidString(text) {
		if strict {
			return UnscannableValue, true, recognize.WithinLimits
		}
		return text, true, recognize.WithinLimits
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
		return scanRedact(text), true, recognize.WithinLimits
	}
	switch mode {
	case scanID:
		out, limit = budget.RedactID(text, sign)
	case scanIDContentPhones:
		out, limit = budget.RedactIDWithContentPhones(text, sign)
	case scanMetadataName:
		out, limit = budget.RedactMetadataNameWith(text, phone)
	case scanNoPhones:
		out, limit = budget.RedactWithoutPhones(text)
	default:
		out, limit = budget.RedactWith(text, phone)
	}
	return out, limit == recognize.WithinLimits, limit
}

// scanTooLong reports whether text has more than ScanTextMaxRunes code points.
func scanTooLong(text string) bool {
	return len(text) > ScanTextMaxRunes && utf8.RuneCountInString(text) > ScanTextMaxRunes
}
