package recognize

import (
	"reflect"
	"regexp"
	"sort"
	"testing"
)

// scrub is the strict scrubber's analyse-then-anonymize step.
func scrub(text string) string {
	return Anonymize(text, Analyze(text))
}

// sortedFindings returns a copy of in ordered by start, end and entity.
func sortedFindings(in []Finding) []Finding {
	out := append([]Finding(nil), in...)
	sort.Slice(out, func(i, j int) bool {
		a, b := out[i], out[j]
		if a.Start != b.Start {
			return a.Start < b.Start
		}
		if a.End != b.End {
			return a.End < b.End
		}
		return a.Entity < b.Entity
	})
	return out
}

type scrubCase struct{ name, in, want string }

func runScrubCases(t *testing.T, cases []scrubCase) {
	t.Helper()
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			if got := scrub(c.in); got != c.want {
				t.Errorf("scrub(%q) = %q, want %q", c.in, got, c.want)
			}
		})
	}
}

func TestIsWordMatchesWordClass(t *testing.T) {
	one := regexp.MustCompile(`^` + wordRE + `$`)
	check := func(r rune) {
		if got, want := isWord(r), one.MatchString(string(r)); got != want {
			t.Errorf("isWord(%U) = %v, word class matches = %v", r, got, want)
		}
	}
	for r := rune(0); r < 0x3100; r++ {
		if r >= 0xD800 && r <= 0xDFFF {
			continue
		}
		check(r)
	}
	for _, r := range []rune{0xFF11, 0x1F130, 0x1F600, 0x1D7CE, 0x10FFFF} {
		check(r)
	}
}

func TestIsWord(t *testing.T) {
	word := []rune{'a', 'Z', '0', '_', 'é', 0x0301, 0x200C, 0x24B6, 0x0661, 0x2160, 0xFF11, 0x017F, 0x212A, 0x65E5}
	nonWord := []rune{' ', '-', '.', '@', ':', 0x00A0, 0x3002, 0x1F600, 0x0000}
	for _, r := range word {
		if !isWord(r) {
			t.Errorf("isWord(%U) = false, want true", r)
		}
	}
	for _, r := range nonWord {
		if isWord(r) {
			t.Errorf("isWord(%U) = true, want false", r)
		}
	}
}

func TestDigitValue(t *testing.T) {
	cases := map[rune]int{
		'0':     0,
		'7':     7,
		0x0661:  1, // ARABIC-INDIC DIGIT ONE
		0xFF19:  9, // FULLWIDTH DIGIT NINE
		0x1D7CE: 0, // MATHEMATICAL BOLD DIGIT ZERO
		0x1D7D9: 1, // MATHEMATICAL DOUBLE-STRUCK DIGIT ONE
		0x1D7FF: 9, // MATHEMATICAL MONOSPACE DIGIT NINE
	}
	for r, want := range cases {
		if got := digitValue(r); got != want {
			t.Errorf("digitValue(%U) = %d, want %d", r, got, want)
		}
	}
}

func TestRemoveDuplicates(t *testing.T) {
	in := []Finding{
		{Entity: EntityIP, Start: 7, End: 9, Score: 0.1},
		{Entity: EntityIP, Start: 7, End: 9, Score: 0.6},
		{Entity: EntityIP, Start: 7, End: 9, Score: 0.6},
		{Entity: EntitySSN, Start: 0, End: 11, Score: 0.05},
		{Entity: EntitySSN, Start: 0, End: 11, Score: 0.5},
		{Entity: EntityCrypto, Start: 15, End: 49, Score: 1},
		{Entity: EntityAPIKey, Start: 0, End: 49, Score: 0.9},
		{Entity: EntityEmail, Start: 0, End: 5, Score: 0},
	}
	want := []Finding{
		{Entity: EntityCrypto, Start: 15, End: 49, Score: 1},
		{Entity: EntityAPIKey, Start: 0, End: 49, Score: 0.9},
		{Entity: EntityIP, Start: 7, End: 9, Score: 0.6},
		{Entity: EntitySSN, Start: 0, End: 11, Score: 0.5},
	}
	if got := removeDuplicates(in); !reflect.DeepEqual(got, want) {
		t.Errorf("removeDuplicates = %v, want %v", got, want)
	}
}

func TestRemoveDuplicatesKeepsHigherScoredSubspan(t *testing.T) {
	// A higher-scored span is processed first, so a lower-scored span that
	// contains it is not dropped (the anonymizer merges them later).
	in := []Finding{
		{Entity: EntityIP, Start: 0, End: 10, Score: 0.1},
		{Entity: EntityIP, Start: 2, End: 5, Score: 0.6},
	}
	want := []Finding{
		{Entity: EntityIP, Start: 2, End: 5, Score: 0.6},
		{Entity: EntityIP, Start: 0, End: 10, Score: 0.1},
	}
	if got := removeDuplicates(in); !reflect.DeepEqual(got, want) {
		t.Errorf("removeDuplicates = %v, want %v", got, want)
	}
}

func TestAnalyzeEmptyText(t *testing.T) {
	if got := Analyze(""); got != nil {
		t.Errorf("Analyze(\"\") = %v, want nil", got)
	}
	if got := scrub(""); got != "" {
		t.Errorf("scrub(\"\") = %q, want empty", got)
	}
}

func TestAnalyzeOffsetsAreBytes(t *testing.T) {
	text := "\U0001F600\U0001F600 user@example.com \U0001F600"
	want := []Finding{{Entity: EntityEmail, Start: 9, End: 25, Score: 1}}
	if got := Analyze(text); !reflect.DeepEqual(got, want) {
		t.Errorf("Analyze = %v, want %v", got, want)
	}
}

func TestNoPII(t *testing.T) {
	runScrubCases(t, []scrubCase{
		{"nopii-prose-01", "The quick brown fox jumps over the lazy dog.", "The quick brown fox jumps over the lazy dog."},
		{"nopii-version-01", "version 1.2.3 released", "version 1.2.3 released"},
		{"nopii-whitespace-01", "   \n\t ", "   \n\t "},
		{"nul-bytes", "a\x00b\x00", "a\x00b\x00"},
	})
}
