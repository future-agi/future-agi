package models

import (
	"fmt"
	"net/url"
	"os"
	"runtime"
	"strings"
	"testing"
	"time"
)

// Run with REDACT_VCOST=1, optionally restricting -run to selected IDs.
// REDACT_VCOST_SMALL=1 substitutes KiB for MiB for the scan-budget cases.
// One VCOST row reports size, fastest of three calls (ns), allocation for
// that same call, and output bytes, with setup and explicit GC untimed.
func TestRedactVCost(t *testing.T) {
	if os.Getenv("REDACT_VCOST") != "1" {
		t.Skip("benchmark gate disabled")
	}
	for _, id := range strings.Fields("VC01 VC02 VC03 VC04 VC05 VC06 VC07 VC08 VC09 VC10 VC11 VC12 VC13 VC14 VC15 VC16") {
		if os.Getenv("REDACT_VCOST_SMALL") == "1" && id != "VC06" && id != "VC16" {
			continue
		}
		t.Run(id, func(t *testing.T) {
			for _, m := range []int{1, 4, 16} {
				n := m << 20
				if os.Getenv("REDACT_VCOST_SMALL") == "1" {
					n = m << 10
				}
				s, values, e2e := vcostInput(id, n)
				if len(s) != n {
					t.Fatal("wrong input length")
				}
				var best time.Duration
				var alloc uint64
				var outLen int
				for range 3 {
					var before, after runtime.MemStats
					runtime.GC()
					runtime.ReadMemStats(&before)
					started := time.Now()
					var out string
					if e2e {
						out = RedactCredentials(s)
					} else {
						out = redactSecretEchoes(s, values)
					}
					elapsed := time.Since(started)
					runtime.ReadMemStats(&after)
					if best == 0 || elapsed < best {
						best, alloc, outLen = elapsed, after.TotalAlloc-before.TotalAlloc, len(out)
					}
				}
				fmt.Printf("VCOST %s %d %d %d %d\n", id, n, best.Nanoseconds(), alloc, outLen)
			}
		})
	}
}

func vcostTile(unit string, n int) string {
	return strings.Repeat(unit, (n+len(unit)-1)/len(unit))[:n]
}

func vcostLines(line string, n int) string {
	return strings.Repeat(line, n/len(line)) + strings.Repeat("\n", n%len(line))
}

func vcostInput(id string, n int) (s string, values []string, e2e bool) {
	const seed = "SAMPLEHOP"
	switch id {
	case "VC01": // Each value is both a prefix and a suffix of longer values.
		for _, k := range []int{6, 7, 15, 63, 64, 65, 511, 1024} {
			values = append(values, strings.Repeat("a", k))
		}
		return strings.Repeat("a", n), values, false
	case "VC02", "VC03": // All five short lengths match on both sides of interior anchors.
		values = []string{"aaaaaa"}
		for k := 1; k <= 5; k++ {
			short := strings.Repeat("a", k)
			values = append(values, short+redacted+short)
		}
		if id == "VC03" {
			// No interior word is full: one uncovered byte every 64 bytes.
			return vcostTile(strings.Repeat("a", 63)+"_", n), values, false
		}
		return strings.Repeat("a", n), values, false
	case "VC04": // One terminal echo, a leftward chain, and pending end anchors.
		return strings.Repeat("a", n-len(seed)) + seed, []string{seed, "a" + redacted}, false
	case "VC05": // One initial echo, mirrored chain with pending end anchors.
		return seed + strings.Repeat("a", n-len(seed)), []string{seed, redacted + "a"}, false
	case "VC06", "VC16": // Distinct records, including acceptance and rejection at KiB sizes.
		count := 400
		if id == "VC16" {
			count = 4096
		}
		for j := range count {
			values = append(values, fmt.Sprintf("SAMPLE-BUDGET-%06d", j))
		}
		return values[0] + strings.Repeat("_", n-len(values[0])), values, false
	case "VC07": // One long, nonperiodic value (1, 2, or 8 MiB), one match.
		p := make([]byte, max(1<<20, n/2))
		x := uint32(1)
		for i := range p {
			x ^= x << 13
			x ^= x >> 17
			x ^= x << 5
			p[i] = 'a' + byte(x%26)
		}
		piece := string(p)
		return piece + strings.Repeat("_", n-len(piece)), []string{piece}, false
	case "VC08": // One long periodic value (1, 2, or 8 MiB), overlapping hits.
		text := vcostTile("ab", n)
		return text, []string{text[:max(1<<20, n/2)]}, false
	case "VC09": // Six- and seven-byte substrings of the marker are anchor-only.
		left, right := redacted[:6], redacted[1:]
		unit := left + seed + right + "_" + left + "_" + right + "_"
		return vcostTile(unit, n), []string{seed, left + redacted + right}, false
	case "VC10": // Six-byte echoes separated by single-byte gaps.
		const piece = "SAMPLE"
		return vcostTile(piece+"_", n), []string{piece}, false
	case "VC11": // Many URLs with password userinfo and plain-text echoes.
		return vcostLines("https://guest:"+seed+"@example.invalid/ "+seed+"\n", n), nil, true
	case "VC12": // Many URLs with a nested, twice %-encoded URL.
		nested := url.QueryEscape(url.QueryEscape("https://guest:" + seed + "@inner.invalid/?key=SAMPLEVALUE"))
		return vcostLines("https://outer.invalid/?next="+nested+" "+seed+"\n", n), nil, true
	case "VC13": // Many URL parameters with empty values, not echoes.
		line := "https://example.invalid/?key=" + strings.Repeat("&key=", 16) + "\n"
		return vcostLines(line, n), nil, true
	case "VC14": // Eight distinct long periodic patterns share a backing string.
		text := vcostTile("ab", n)
		for k := range 8 {
			values = append(values, text[:n/2-k*2])
		}
		return text, values, false
	case "VC15": // One long recorded value that has many marker separators.
		p := vcostTile(redacted+"a", max(1<<20, n/2))
		return p + strings.Repeat("_", n-len(p)), []string{p}, false
	}
	panic("unknown case ID")
}
