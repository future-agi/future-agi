package piiscrub

import (
	"strings"
	"testing"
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
		if got, _ := (*Cache)(nil).ScanText(text, true); got != UnscannableValue {
			t.Errorf("%d runes of %q: strict ScanText = %.40q, want UnscannableValue", ScanTextMaxRunes+1, filler, got)
		}
		if got, _ := (*Cache)(nil).ScanText(text, false); got != text {
			t.Errorf("%d runes of %q: best-effort ScanText changed the text", ScanTextMaxRunes+1, filler)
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
