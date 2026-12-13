package piiscrub

import (
	"strconv"
	"strings"
	"testing"

	"github.com/future-agi/future-agi/fi-collector/pkg/piiscrub/recognize"
)

func TestScanTextEmpty(t *testing.T) {
	for _, strict := range []bool{true, false} {
		got, err := NewCache().ScanText("", strict)
		if err != nil || got != "" {
			t.Errorf("ScanText(\"\", %v) = %q, %v; want empty, nil", strict, got, err)
		}
	}
}

func TestScanTextRedacts(t *testing.T) {
	got, err := NewCache().ScanText("contact user@example.com today", true)
	if err != nil {
		t.Fatal(err)
	}
	if want := "contact <EMAIL_ADDRESS> today"; got != want {
		t.Errorf("ScanText = %q, want %q", got, want)
	}
}

func TestScanTextInvalidUTF8(t *testing.T) {
	text := "user@example.com \xff"
	if got, _ := NewCache().ScanText(text, true); got != UnscannableValue {
		t.Errorf("strict ScanText of invalid UTF-8 = %q, want UnscannableValue", got)
	}
	if got, _ := NewCache().ScanText(text, false); got != text {
		t.Errorf("best-effort ScanText of invalid UTF-8 changed the text")
	}
}

func TestScanTextLengthCap(t *testing.T) {
	// The filler matches no pattern, so a scanned value comes back unchanged.
	for _, filler := range []string{" ", "é"} {
		for _, n := range []int{ScanTextMaxRunes - 1, ScanTextMaxRunes} {
			text := strings.Repeat(filler, n)
			if got, _ := (*Cache)(nil).ScanText(text, true); got != text {
				t.Errorf("%d runes of %q: strict ScanText changed the text", n, filler)
			}
		}
		text := strings.Repeat(filler, ScanTextMaxRunes+1)
		for _, strict := range []bool{true, false} {
			if got, _ := (*Cache)(nil).ScanText(text, strict); got != UnscannableValue {
				t.Errorf("over-length text was not masked (strict=%t)", strict)
			}
		}
	}
}

func TestScanTextCache(t *testing.T) {
	calls := 0
	defer scanSwapRedact(func(string) string {
		calls++
		return "scanned"
	})()
	c := NewCache()
	for i := 0; i < 3; i++ {
		if got, _ := c.ScanText("abc", true); got != "scanned" {
			t.Fatalf("ScanText = %q, want the scan result", got)
		}
	}
	if calls != 1 {
		t.Errorf("scanned %d times, want 1", calls)
	}
	_, _ = c.ScanText("abc", false)
	if calls != 2 {
		t.Errorf("strict and best-effort results share a cache entry")
	}
	_, _ = NewCache().ScanText("abc", true)
	if calls != 3 {
		t.Errorf("a new Cache reused another Cache's result")
	}
	var zero Cache
	if got, _ := zero.ScanText("abc", true); got != "scanned" {
		t.Errorf("zero Cache: ScanText = %q", got)
	}
}

func TestScanTextRequestCacheLimits(t *testing.T) {
	const block = 512 << 10 // below the scan length limit
	for _, tc := range []struct {
		name        string
		n, keyBytes int
	}{
		{"entries", maxCacheEntries, 8},
		{"key bytes", maxCacheKeyBytes / block, block},
	} {
		t.Run(tc.name, func(t *testing.T) {
			b := NewRequestBudget(2)
			projects := []*Cache{NewCacheWithBudget(b), NewCacheWithBudget(b)}
			// Exercise real insertions across two project maps, without timing
			// the recognizers on the filler. Restore them for the misses below.
			func() {
				defer scanSwapRedact(func(s string) string { return s })()
				pad := strings.Repeat("x", tc.keyBytes)
				for i := range tc.n {
					id := strconv.Itoa(i)
					key := id + pad[len(id):]
					if got, err := projects[i%2].ScanText(key, true); err != nil || got != key {
						t.Fatal("clean scan changed during cache fill")
					}
				}
			}()
			for i, c := range projects {
				if len(c.results) != tc.n/2 {
					t.Fatal("cache did not fill to the inclusive request limit")
				}
				email := []string{"first@example.org", "second@example.org"}[i]
				if got, err := c.ScanText(email, true); err != nil || got != "<EMAIL_ADDRESS>" {
					t.Fatal("uncached contact was not redacted after the cache filled")
				}
				if got, err := c.ScanText(strings.Repeat("::,", 10_001), false); err != nil || got != UnscannableValue || c.MaskedByCap() != 1 {
					t.Fatal("per-value refusal did not mask the whole leaf after the cache filled")
				}
				if len(c.results) != tc.n/2 {
					t.Fatal("a project cache grew past the request limit")
				}
				// A value refused by the per-value limit is recorded even when
				// the cache is full, so a repeat is masked without another
				// charge. Reaching that limit costs its candidates, so an
				// attempt can record only a few such values.
				if len(c.capped) != 1 {
					t.Fatal("the refused value was not recorded once")
				}
				if got, err := c.ScanText(strings.Repeat("::,", 10_001), false); err != nil || got != UnscannableValue || c.MaskedByCap() != 2 {
					t.Fatal("a repeat of the refused value was not masked from the record")
				}
			}
			if b.cacheEntries != tc.n || b.cacheKeyBytes != tc.n*tc.keyBytes {
				t.Fatal("request cache totals do not match retained keys")
			}
		})
	}
}

// Leave n units available to one cache without pre-scanning a large batch.
// At these project counts every other project holds a one-candidate reserve.
func cacheWithSmallAllowance(n int) *Cache {
	return NewCacheWithBudget(NewRequestBudget(recognize.MaxRequestFindings - n + 1))
}

// Return a request with no finding units left for its next project: a
// one-candidate reserve for every unit leaves no shared pool, and every
// reserve is already claimed. Copy the value for each fresh request.
func requestWithNoAllowance() RequestBudget {
	var b RequestBudget
	b.ReserveProjects(recognize.MaxRequestFindings)
	for range recognize.MaxRequestFindings {
		b.Project()
	}
	return b
}

func TestScanTextCleanLeavesNeedNoFindingBudget(t *testing.T) {
	req := requestWithNoAllowance()
	c := NewCacheWithBudget(&req)
	const prose = "ordinary prose ordinary prose ordinary prose"
	for i := 0; i < 4; i++ {
		in := benchTextID(i) + prose
		if got, err := c.ScanText(in, true); err != nil || got != in {
			t.Fatal("candidate-free text was masked without finding budget")
		}
	}
	if got, err := c.ScanText("one@example.com", true); err != nil || got != UnscannableValue {
		t.Fatal("a cache with no finding units admitted a candidate")
	}
	if len(c.results) != 4 || c.MaskedByBudget() != 1 {
		t.Fatal("clean leaves must be cached and the candidate masked by the budget")
	}
}

func TestCacheDoneReturnsReserveOnce(t *testing.T) {
	// One-candidate reserves for every unit leave no shared pool, so only a
	// released reserve can pay for a second candidate.
	b := NewRequestBudget(recognize.MaxRequestFindings)
	finished, next := NewCacheWithBudget(b), NewCacheWithBudget(b)
	finished.Done()
	finished.Done()
	for _, tc := range []struct{ in, want string }{
		{"one@example.com", "<EMAIL_ADDRESS>"},  // own reserve
		{"two@example.com", "<EMAIL_ADDRESS>"},  // the released reserve
		{"three@example.com", UnscannableValue}, // nothing left
	} {
		if got, err := next.ScanText(tc.in, true); err != nil || got != tc.want {
			t.Fatal("a released reserve must be available exactly once")
		}
	}
	(*Cache)(nil).Done()
	var zero Cache
	zero.Done()
}

func TestScanTextCacheAfterExhaustion(t *testing.T) {
	c := cacheWithSmallAllowance(1)
	check := func(in, want string, strict bool) {
		t.Helper()
		if got, err := c.ScanText(in, strict); err != nil || got != want {
			t.Fatal("incorrect cached result or work-limit refusal")
		}
	}
	check("clean", "clean", true)
	check("\xff", UnscannableValue, true)
	check("one@example.com", "<EMAIL_ADDRESS>", true)
	check("two@example.com", UnscannableValue, true)
	check("two@example.com", UnscannableValue, true) // request-budget refusals are not cached
	check("two@example.com", UnscannableValue, false)
	check("another clean leaf", "another clean leaf", true)
	check("clean", "clean", true)
	check("\xff", UnscannableValue, true)
	check("one@example.com", "<EMAIL_ADDRESS>", true)
	if len(c.results) != 4 || c.MaskedByBudget() != 3 || c.MaskedByCap() != 0 {
		t.Fatal("cache hits, clean misses and work refusals must be accounted separately")
	}
}

func TestScanTextReusesValueCapMarker(t *testing.T) {
	// Two per-value allowances. Revalidating even one duplicate would leave
	// no budget for the contact details in the next leaf.
	c := cacheWithSmallAllowance(20_000)
	s := strings.Repeat("::,", 10_001)
	checkCap := func(strict bool) {
		t.Helper()
		if got, err := c.ScanText(s, strict); err != nil || got != UnscannableValue {
			t.Fatal("per-value refusal did not mask the whole leaf")
		}
	}
	checkCap(false)
	checkCap(true)
	checkCap(false)
	if got, err := c.ScanText("contact qa@example.org or call 2025550142", true); err != nil || got != "contact <EMAIL_ADDRESS> or call <PHONE_NUMBER>" {
		t.Fatal("repeated cap refusal spent the budget needed for another leaf")
	}
	if got, err := c.ScanText(strings.Repeat("::,", 10_000), true); err != nil || got != UnscannableValue {
		t.Fatal("the initial capped scan must still charge the candidates it admitted")
	}
	checkCap(true) // cached reason survives request exhaustion
	if c.MaskedByCap() != 4 || c.MaskedByBudget() != 1 {
		t.Fatal("work-limit counts must reflect masked occurrences, not cache misses")
	}
}

func TestScanTextRecoversPanic(t *testing.T) {
	fail := true
	defer scanSwapRedact(func(string) string {
		if fail {
			panic("injected failure")
		}
		return "scanned"
	})()
	c := NewCache()
	if got, err := c.ScanText("abc", true); got != UnscannableValue || err != nil {
		t.Errorf("strict ScanText after a panic = %q, %v; want UnscannableValue, nil", got, err)
	}
	if got, err := c.ScanText("abc", false); got != "abc" || err != nil {
		t.Errorf("best-effort ScanText after a panic = %q, %v; want the text, nil", got, err)
	}
	fail = false
	if got, _ := c.ScanText("abc", true); got != "scanned" {
		t.Errorf("a failed scan was cached: ScanText = %q", got)
	}
}

// scanSwapRedact replaces scanRedact and returns the function that restores
// it.
func scanSwapRedact(f func(string) string) func() {
	saved := scanRedact
	scanRedact = f
	return func() { scanRedact = saved }
}
