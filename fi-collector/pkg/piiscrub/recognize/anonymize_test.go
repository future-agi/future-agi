package recognize

import (
	"math/bits"
	"strings"
	"testing"
)

func TestAnonymizeIDSignsOverlapsButNotTouchingHits(t *testing.T) {
	findings := []Finding{
		{Entity: EntityPhone, Start: 0, End: 3, Score: 0.4},
		{Entity: EntitySSN, Start: 2, End: 5, Score: 1},
		{Entity: EntityIP, Start: 4, End: 7, Score: 1}, // same score, later start
		{Entity: EntityEmail, Start: 7, End: 9, Score: 1},
	}
	sign := func(s string) string {
		switch s {
		case "abcdefg":
			return "111111111111"
		case "hi":
			return "222222222222"
		}
		t.Fatal("signed only part of an overlap or joined touching hits")
		return ""
	}
	if got := anonymizeID("abcdefghi!", findings, sign); got != "<SSN:111111111111><EMAIL_ADDRESS:222222222222>!" {
		t.Fatal("incorrect ID overlap tokens")
	}
}

func TestAnonymize(t *testing.T) {
	cases := []struct {
		name     string
		text     string
		findings []Finding
		want     string
	}{
		{
			name: "no findings",
			text: "plain",
			want: "plain",
		},
		{
			name: "partial overlap across entities clips the earlier span",
			text: "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ",
			findings: []Finding{
				{Entity: EntityCreditCard, Start: 0, End: 17, Score: 1},
				{Entity: EntitySSN, Start: 14, End: 25, Score: 0.5},
			},
			want: "<CREDIT_CARD><SSN>PQRSTUVWXYZ",
		},
		{
			name: "contained span of another entity is dropped",
			text: "abcdefghij",
			findings: []Finding{
				{Entity: EntityCrypto, Start: 2, End: 6, Score: 1},
				{Entity: EntityAPIKey, Start: 0, End: 10, Score: 0.9},
			},
			want: "<API_KEY>",
		},
		{
			name: "same span: the higher score wins",
			text: "abcdef",
			findings: []Finding{
				{Entity: EntityIP, Start: 0, End: 6, Score: 0.6},
				{Entity: EntitySSN, Start: 0, End: 6, Score: 0.05},
			},
			want: "<IP_ADDRESS>",
		},
		{
			name: "same span, same score: the earlier finding loses",
			text: "abcdef",
			findings: []Finding{
				{Entity: EntitySSN, Start: 0, End: 6, Score: 0.4},
				{Entity: EntityPhone, Start: 0, End: 6, Score: 0.4},
			},
			want: "<PHONE_NUMBER>",
		},
		{
			name: "overlapping spans of one entity merge",
			text: "abcdefghij",
			findings: []Finding{
				{Entity: EntityIP, Start: 1, End: 5, Score: 0.6},
				{Entity: EntityIP, Start: 3, End: 8, Score: 0.1},
			},
			want: "a<IP_ADDRESS>ij",
		},
		{
			name: "touching spans of one entity stay apart",
			text: "abcdefghij",
			findings: []Finding{
				{Entity: EntityIP, Start: 0, End: 4, Score: 0.6},
				{Entity: EntityIP, Start: 4, End: 8, Score: 0.6},
			},
			want: "<IP_ADDRESS><IP_ADDRESS>ij",
		},
		{
			name: "space gap merges",
			text: "aaa  bbb",
			findings: []Finding{
				{Entity: EntityEmail, Start: 0, End: 3, Score: 1},
				{Entity: EntityEmail, Start: 5, End: 8, Score: 1},
			},
			want: "<EMAIL_ADDRESS>",
		},
		{
			name: "space and final newline gap merges and drops the newline",
			text: "aaa \nbbb",
			findings: []Finding{
				{Entity: EntityEmail, Start: 0, End: 3, Score: 1},
				{Entity: EntityEmail, Start: 5, End: 8, Score: 1},
			},
			want: "<EMAIL_ADDRESS>",
		},
		{
			name: "two newlines do not merge",
			text: "aaa \n\nbbb",
			findings: []Finding{
				{Entity: EntityEmail, Start: 0, End: 3, Score: 1},
				{Entity: EntityEmail, Start: 6, End: 9, Score: 1},
			},
			want: "<EMAIL_ADDRESS> \n\n<EMAIL_ADDRESS>",
		},
		{
			name: "newline alone does not merge",
			text: "aaa\nbbb",
			findings: []Finding{
				{Entity: EntityEmail, Start: 0, End: 3, Score: 1},
				{Entity: EntityEmail, Start: 4, End: 7, Score: 1},
			},
			want: "<EMAIL_ADDRESS>\n<EMAIL_ADDRESS>",
		},
		{
			name: "space gap between different entities does not merge",
			text: "aaa bbb",
			findings: []Finding{
				{Entity: EntityEmail, Start: 0, End: 3, Score: 1},
				{Entity: EntityIP, Start: 4, End: 7, Score: 0.6},
			},
			want: "<EMAIL_ADDRESS> <IP_ADDRESS>",
		},
		{
			name: "last contributor wins an equal-score component tie",
			text: "abcdef",
			findings: []Finding{
				{Entity: EntityIP, Start: 0, End: 3, Score: 1},
				{Entity: EntityEmail, Start: 0, End: 6, Score: 1},
				{Entity: EntityIP, Start: 2, End: 6, Score: 0.6},
			},
			want: "<IP_ADDRESS>",
		},
		{
			name: "space merge follows completion order rather than start order",
			text: "ab  cdefgh",
			findings: []Finding{
				{Entity: EntityIP, Start: 0, End: 2, Score: 1},
				{Entity: EntityIP, Start: 4, End: 9, Score: 1},
				{Entity: EntitySSN, Start: 5, End: 10, Score: 1},
				{Entity: EntityIP, Start: 7, End: 9, Score: 1},
			},
			want: "<IP_ADDRESS>  <IP_ADDRESS><SSN>",
		},
		{
			name: "space merge keeps coverage when it encloses a surviving component",
			text: "abcd  e",
			findings: []Finding{
				{Entity: EntityIP, Start: 0, End: 4, Score: 1},
				{Entity: EntitySSN, Start: 1, End: 5, Score: 1},
				{Entity: EntityIP, Start: 3, End: 4, Score: 1},
				{Entity: EntityIP, Start: 6, End: 7, Score: 1},
			},
			want: "<IP_ADDRESS><SSN>",
		},
		{
			name: "unknown entity gets a generic token",
			text: "abc",
			findings: []Finding{
				{Entity: "OTHER", Start: 0, End: 3, Score: 1},
			},
			want: "<OTHER>",
		},
	}
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			in := append([]Finding(nil), c.findings...)
			if got := Anonymize(c.text, c.findings); got != c.want {
				t.Errorf("unexpected anonymization (length %d, want %d)", len(got), len(c.want))
			}
			for i := range in {
				if in[i] != c.findings[i] {
					t.Errorf("Anonymize modified its input")
				}
			}
		})
	}
}

func TestSpaceGap(t *testing.T) {
	cases := []struct {
		gap  string
		want bool
	}{
		{" ", true},
		{"   ", true},
		{" \n", true},
		{"", false},
		{"\n", false},
		{"\t", false},
		{" ", false},
		{" \n\n", false},
		{"\n ", false},
		{" x ", false},
	}
	for _, c := range cases {
		text := "a" + c.gap + "b"
		if got := spaceGap(text, 1, 1+len(c.gap)); got != c.want {
			t.Errorf("spaceGap(%q) = %v, want %v", c.gap, got, c.want)
		}
	}
	if spaceGap("ab", 2, 1) {
		t.Errorf("spaceGap with a reversed range = true, want false")
	}
}

func TestAnonymizeRejectsOutOfRange(t *testing.T) {
	defer func() {
		if recover() == nil {
			t.Errorf("Anonymize did not panic on a finding past the end")
		}
	}()
	Anonymize("abc", []Finding{{Entity: EntityEmail, Start: 0, End: 4, Score: 1}})
}

func TestAnonymizeCoveringAboveLimit(t *testing.T) {
	// Many findings take the covering path: every covered character is still
	// replaced.
	var b strings.Builder
	var findings []Finding
	for i := 0; i <= exactConflictLimit; i++ {
		start := b.Len()
		b.WriteString("1.1.1.1")
		findings = append(findings, Finding{Entity: EntityIP, Start: start, End: b.Len(), Score: 0.6})
		b.WriteString(",")
	}
	findings = append(findings, Finding{Entity: EntitySSN, Start: 2, End: 5, Score: 0.05})
	got := Anonymize(b.String(), findings)
	if strings.Contains(got, "1.1") {
		t.Errorf("covering path left a covered span")
	}
	want := strings.Repeat("<IP_ADDRESS>,", exactConflictLimit+1)
	if got != want {
		t.Errorf("covering path output differs (len %d, want %d)", len(got), len(want))
	}
}

func TestScrubManyFindingsIsBounded(t *testing.T) {
	text := strings.Repeat("192.0.2.1, ", exactConflictLimit+10)
	got := scrub(text)
	if strings.Contains(got, "192.0.2.1") {
		t.Errorf("an address survived the covering path")
	}
}

func TestAnonymizeConflictThreshold(t *testing.T) {
	for _, n := range []int{exactConflictLimit, exactConflictLimit + 1} {
		findings := make([]Finding, n)
		for i := range findings {
			findings[i] = Finding{Entity: EntityIP, Start: 2 * i, End: 2*i + 1, Score: 1}
		}
		want := "<IP_ADDRESS> "
		if n > exactConflictLimit {
			want = strings.Repeat(want, n)
		}
		if got := Anonymize(strings.Repeat("x ", n), findings); got != want {
			t.Errorf("unexpected space handling at %d findings", n)
		}
	}
}

func TestAnonymizeFindingWork(t *testing.T) {
	// Exercise both strategies, including the largest exact input. Disjoint
	// spans all survive, so counting visits catches all-pairs conflict scans.
	for _, n := range []int{exactConflictLimit, maxValueFindings} {
		text := strings.Repeat("x,", n)
		findings := make([]Finding, n)
		for i := range findings {
			// 1009 is coprime to both sizes: every span, out of order.
			start := 2 * ((1009 * i) % n)
			findings[i] = Finding{Entity: EntityIP, Start: start, End: start + 1, Score: 1}
		}
		out, work := anonymize(text, findings)
		if out != strings.Repeat("<IP_ADDRESS>,", n) {
			t.Fatalf("incomplete replacement at %d findings", n)
		}
		bound := n * (8 + 3*bits.Len(uint(n)))
		if work < n || work > bound {
			t.Errorf("%d disjoint findings took %d visits/comparisons, want [%d,%d]", n, work, n, bound)
		}
		// Same permutation, but now every interval intersects all the
		// others. This catches pairwise work on conflicts specifically.
		for i := range findings {
			start := findings[i].Start / 2
			findings[i].Start, findings[i].End = start, start+n
		}
		out, work = anonymize(text, findings)
		if out != "<IP_ADDRESS>," || work < n || work > bound {
			t.Errorf("incorrect covering or work for %d overlapping findings: %d visits/comparisons", n, work)
		}
	}
}

func TestFindingBudgetLimits(t *testing.T) {
	// The context-independent IP pattern yields one candidate per field.
	const field = "::,"
	text := strings.Repeat(field, maxValueFindings)
	want := strings.Repeat("<IP_ADDRESS>,", maxValueFindings)
	var b FindingBudget
	for i := 0; i < MaxRequestFindings/maxValueFindings; i++ {
		suffix := strings.Repeat(" ", i)
		if got, reason := b.Redact(text + suffix); reason != WithinLimits || got != want+suffix {
			t.Fatalf("value %d at the per-value limit was not fully scanned", i)
		}
	}
	if b.used != MaxRequestFindings {
		t.Fatalf("incorrect accounting at request limit: used %d", b.used)
	}
	if got, reason := b.Redact(text); reason != RequestLimit || got != UnscannableValue {
		t.Fatal("new candidates after request limit were not refused")
	}

	var fresh FindingBudget
	if got, reason := fresh.Redact(text + field); reason != ValueLimit || got != UnscannableValue {
		t.Fatal("value one over the per-value limit was not masked")
	}
	if fresh.used != maxValueFindings {
		t.Fatalf("refused scan charged %d findings", fresh.used)
	}
	if got, reason := fresh.Redact(field); reason != WithinLimits || got != "<IP_ADDRESS>," {
		t.Fatal("per-value refusal exhausted a fresh request")
	}
}

func TestFindingBudgetInsufficientRemainder(t *testing.T) {
	b := FindingBudget{used: MaxRequestFindings - 1}
	if got, reason := b.Redact("plain"); reason != WithinLimits || got != "plain" || b.used != MaxRequestFindings-1 {
		t.Fatal("a scan without candidates should cost no units")
	}
	if got, reason := b.Redact("::,::,"); reason != RequestLimit || got != UnscannableValue || b.used != MaxRequestFindings {
		t.Fatal("value crossing the request limit was not masked whole")
	}
	if got, reason := b.Redact("still plain"); reason != WithinLimits || got != "still plain" || b.used != MaxRequestFindings {
		t.Fatal("candidate-free value did not pass after exhaustion")
	}
}
