package recognize

import (
	"reflect"
	"regexp"
	"sort"
	"strings"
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
				t.Fatal("unexpected analysis or anonymization")
			}
			if got, reason := new(FindingBudget).Redact(c.in); got != c.want || reason != WithinLimits {
				t.Fatal("bounded scan differs from expected anonymization")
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

func TestCandidateCollectionStopsAtLimit(t *testing.T) {
	// Count candidate visits at the collection boundary, not output tokens
	// after de-duplication. One overflow probe is needed for an inclusive cap.
	for _, tc := range []struct {
		name, field string
		limit       int
	}{
		{"literal", "::,", maxValueFindings},
		{"email", "a@example.com,", 8},
		{"invalid domain", "a@example.invalid,", 8},
		{"phone", "5550123,", 8},
		{"crypto shape", "1" + strings.Repeat("z", 26) + ",", 8},
	} {
		t.Run(tc.name, func(t *testing.T) {
			visits := 0
			found, ok := contentScan.collectCandidates(strings.Repeat(tc.field, 8*tc.limit), func() bool {
				visits++
				return visits <= tc.limit
			})
			if ok || found != nil || visits != tc.limit+1 {
				t.Fatalf("did not stop and discard partial scan at cap: %d visits", visits)
			}
		})
	}
}

func TestDoubleColonUsesOneCandidateWhenCovered(t *testing.T) {
	const n = maxValueFindings/2 + 1
	var b FindingBudget
	out, reason := b.Redact(strings.Repeat("std::vector,", n))
	if reason != WithinLimits || b.used != n || out != strings.Repeat("std<IP_ADDRESS>vector,", n) {
		t.Fatal("a literal already covered by the IPv6 recognizer must not be admitted twice")
	}
}

func TestProjectSharesProtectLaterProjects(t *testing.T) {
	const projects = 3
	r := NewRequestBudget(projects)
	for i := range projects {
		p := r.Project()
		const reserve = MaxRequestFindings / (4 * projects)
		n := reserve
		if i == 0 {
			n += MaxRequestFindings - projects*reserve // entire shared pool, including rounding
		}
		for range n {
			if p.admit(0) != WithinLimits {
				t.Fatalf("project %d lost its reserved share", i)
			}
		}
		if p.admit(0) != RequestLimit {
			t.Fatalf("project %d exceeded its share and the common pool", i)
		}
	}
	if r.Project().admit(0) != RequestLimit {
		t.Fatal("an extra cache must not create new budget")
	}
}

// admitAll admits up to n candidates and reports how many were admitted.
func admitAll(b *FindingBudget, n int) int {
	for i := range n {
		if b.admit(0) != WithinLimits {
			return i
		}
	}
	return n
}

func TestReleasedReserveReturnsToPool(t *testing.T) {
	// Demands of 1 and 75,000 fit in the request allowance. Without the
	// release, the large project would stop at its 10,000 reserve plus the
	// 60,000 pool.
	r := NewRequestBudget(2)
	small, large := r.Project(), r.Project()
	if admitAll(small, 1) != 1 {
		t.Fatal("small project lost its reserve")
	}
	small.Release()
	if got := admitAll(large, MaxRequestFindings); got != MaxRequestFindings-1 {
		t.Fatalf("large project admitted %d candidates, want every unit the small one left", got)
	}
}

func TestReleaseKeepsLaterReserves(t *testing.T) {
	// A large project scanned before a small one may use a released reserve
	// and the pool, but never the reserve of a project not yet scanned.
	const projects = 3
	const share = MaxRequestFindings / (4 * projects)
	r := NewRequestBudget(projects)
	early, large, late := r.Project(), r.Project(), r.Project()
	if admitAll(early, 1) != 1 {
		t.Fatal("early project lost its reserve")
	}
	early.Release()
	if got := admitAll(large, MaxRequestFindings); got != MaxRequestFindings-1-share {
		t.Fatalf("large project admitted %d candidates, want everything except the later reserve", got)
	}
	large.Release()
	if got := admitAll(late, MaxRequestFindings); got != share {
		t.Fatalf("later project admitted %d candidates, want its full reserve", got)
	}
	if r.used != MaxRequestFindings {
		t.Fatal("released reserves must not create or lose request allowance")
	}
}

func TestReleaseIsIdempotent(t *testing.T) {
	r := NewRequestBudget(2)
	a, b := r.Project(), r.Project()
	if admitAll(a, 1) != 1 {
		t.Fatal("project lost its reserve")
	}
	a.Release()
	pool := r.pool
	a.Release()
	if r.pool != pool || a.remaining != 0 {
		t.Fatal("a second release changed the pool")
	}
	b.Release()
	b.Release()
	if r.pool != MaxRequestFindings-r.used || b.remaining != 0 {
		t.Fatal("the pool must hold exactly the unspent allowance after every release")
	}
	// A released project may still draw from the pool.
	if a.admit(0) != WithinLimits || r.pool != MaxRequestFindings-r.used {
		t.Fatal("a released project could not use the pool")
	}
	(*FindingBudget)(nil).Release()
	standalone := new(FindingBudget)
	standalone.Release()
	if admitAll(standalone, 1) != 1 {
		t.Fatal("releasing a standalone budget changed its allowance")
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
