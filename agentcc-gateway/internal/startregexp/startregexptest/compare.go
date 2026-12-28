// Package startregexptest checks that what uses startregexp finds the same as its plain
// expression, and in a time that grows in proportion to the text.
package startregexptest

import (
	"math"
	"math/rand/v2"
	"strings"
	"testing"
	"time"
)

// The parts of the texts: starts of credentials in every spelling that (?i) takes for the
// same, what can stand before and after one, and what only looks like it.
var (
	starts = strings.Fields("sk- AIza gsk_ xai- pplx- hf_ r8_ nvapi- AKIA ASIA bearer basic x-api api key token access secret password " +
		"api_key x-api-key access_token access-token ba\u017fic \u017fecret pa\u017fsword acce\u017fs_token \u212aey to\u212aen api_\u212aey")
	borders = []string{"", "", " ", "  ", "-", "_", ".", "=", "==", ":", ": ", `="`, `"`, "'", "/", "a", "Z", "7", "\t", "\n", "\r\n", `\`, `\\`, `\n`, `\r`, `\B`,
		`\u003d`, `\U003D`, `\u00e`, `\u00zz`, "u0041", "\u00e9", "\u017f", "\u212a", "\u4e2d", "\xff", "\xc5", "\xbf", "\xe2\x84", "\x00", ",", ";", "&", "REDACTED"}
	tokenLetters = []string{"0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyzABC0189", "abcXYZ019-_", "abcXYZ019-._~+/", "abc=\\", "a\u017f\u212a"}
	lengths      = []int{0, 1, 7, 8, 9, 15, 16, 16, 16, 17, 19, 20, 21, 29, 30, 31, 45}
)

func text(r *rand.Rand, often, letters string) string {
	pick := func(of []string) string { return of[r.IntN(len(of))] }
	var b strings.Builder
	for range 1 + r.IntN(8) {
		b.WriteString(pick(borders))
		start, tail := pick(starts), []rune(pick(tokenLetters))
		if r.IntN(3) > 0 {
			start, tail = often, []rune(letters)
		}
		switch r.IntN(8) {
		case 0:
			start = strings.ToUpper(start)
		case 1:
			start = strings.ToLower(start)
		case 2:
			start = start[:r.IntN(len(start))]
		}
		b.WriteString(start)
		if r.IntN(4) == 0 {
			b.WriteString(pick(borders))
		}
		for range lengths[r.IntN(len(lengths))] {
			b.WriteRune(tail[r.IntN(len(tail))])
		}
	}
	return b.String()
}

// Compare fails t when got does not give what want gives, for one of n texts. Most
// parts of them are often and some of letters, and one text in ten or more must have a match.
func Compare(t *testing.T, n int, seed uint64, often, letters string, want, got func(string) string) {
	t.Helper()
	r, matches := rand.New(rand.NewPCG(seed, 1)), 0
	for range n {
		s := text(r, often, letters)
		w := want(s)
		if g := got(s); g != w {
			t.Fatalf("text %q\nwant %q\ngot  %q", s, w, g)
		}
		if w != s {
			matches++
		}
	}
	if matches < n/10 {
		t.Fatalf("only %d of %d texts have a match", matches, n)
	}
}

// InProportion fails t when find takes much more than eight times as long for a text that is
// eight times as long. starts are parts of texts that are full of places where a match could
// start.
func InProportion(t *testing.T, starts []string, find func(text string)) {
	t.Helper()
	if len(starts) == 0 {
		t.Error("give it a text")
	}
	for _, start := range starts {
		const size = 8 << 10 // small, so that work that grows with the square still ends
		short, long := strings.Repeat(start, size/len(start)), strings.Repeat(start, 8*size/len(start))
		var once, took time.Duration
		for range 5 { // the same work can take twice the time while other programs run
			once = max(processorTime(func() { find(short) }), time.Millisecond)
			if took = processorTime(func() { find(long) }); took <= 24*once {
				break
			}
		}
		if took > 24*once {
			t.Errorf("%q: %v, and %v for a text that is 8 times as long", start, once, took)
		}
	}
}

// processorTime is that of the fastest of three runs of work.
func processorTime(work func()) time.Duration {
	fastest := time.Duration(math.MaxInt64)
	for range 3 {
		start := userTime()
		work()
		fastest = min(fastest, userTime()-start)
	}
	return fastest
}
