package recognize

import (
	"strings"
	"testing"
)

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
				t.Errorf("Anonymize = %q, want %q", got, c.want)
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
