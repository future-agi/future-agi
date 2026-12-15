package recognize

import (
	"reflect"
	"testing"
)

// Check the streaming collector against the unbudgeted recognizer, including
// range offsets, other-entity precedence and extension coverage.
func checkPhoneCollectors(t *testing.T, text string, other []Finding) []Finding {
	t.Helper()
	want := findPhones(text, append([]Finding(nil), other...))
	got, ok := contentScan.collectPhones(text, append([]Finding(nil), other...), func() bool { return true })
	if !ok || !reflect.DeepEqual(sortedFindings(got), sortedFindings(want)) {
		t.Fatal("streaming and unbudgeted phone findings differ")
	}
	return got
}

// Regional examples exercise shapes, not number allocation. UK and FE are the
// reference's region arguments, not substitutions of ISO country codes. Its
// international matcher also accepts numbers with an explicit country prefix.
func TestPhoneRegionShapes(t *testing.T) {
	for _, tc := range []struct{ region, number string }{
		{"US", "(212) 555-0123"},
		{"UK", "+44 20 7946 0958"},
		{"DE", "030 1234567"},
		{"FE", "+33 1 99 00 00 00"},
		{"IL", "050-555-0123"},
		{"IN", "+91 98765 43210"},
		{"CA", "416.555.0123"},
		{"BR", "+55 (11) 95555-0123"},
	} {
		t.Run(tc.region, func(t *testing.T) {
			const prefix = "☎ "
			text := prefix + tc.number + "."
			want := Finding{Entity: EntityPhone, Start: len(prefix), End: len(text) - 1, Score: 0.4}
			if got := checkPhoneCollectors(t, text, nil); len(got) != 1 || got[0] != want {
				t.Fatal("expected one complete phone finding at the base score")
			}
		})
	}
}

func TestPhoneExtensionsAndBounds(t *testing.T) {
	for _, tc := range []struct{ name, text, want string }{
		{"x", "212-555-0123x123", "<PHONE_NUMBER>"},
		{"ext", "212-555-0123 ext 123", "<PHONE_NUMBER>"},
		{"period", "212-555-0123 EXT. 123", "<PHONE_NUMBER>"},
		{"hash", "212-555-0123 #123", "<PHONE_NUMBER>"},
		{"international and extension", "+1 (212) 555-0123 x123", "<PHONE_NUMBER>"},
		{"unicode", "＋１　（２１２）５５５‐０１２３", "<PHONE_NUMBER>"},
		{"six digits", "555012", "555012"},
		{"seven digits", "555-0123", "<PHONE_NUMBER>"},
		{"fifteen digits", "+123456789012345 ext. 4321", "<PHONE_NUMBER>"},
		{"sixteen digits", "2026120507001234", "2026120507001234"},
		{"date and time", "2026-12-05 07:00", "2026-12-05 07:00"},
		{"clock near phone", "07:00:45.123456 212 555 0123", "07:00:45.123456 <PHONE_NUMBER>"},
		{"dotted phone", "dev 212.555.0123", "dev <PHONE_NUMBER>"},
		{"version label", "version 212.555.0123", "version <PHONE_NUMBER>"},
		{"long dotted version", "version 1.63.0.2026", "version <PHONE_NUMBER>"},
		{"invalid address", "212.555.0.123", "<PHONE_NUMBER>"},
		{"tilde", "212~555~0123", "<PHONE_NUMBER>"},
		{"tilde variants", "2∼12～555⁓0123", "<PHONE_NUMBER>"},
		{"format characters", "2­12​555⁠0123", "<PHONE_NUMBER>"},
		{"square brackets", "[212] 555-0123", "<PHONE_NUMBER>"},
		{"fullwidth punctuation", "［212］ 555／0123", "<PHONE_NUMBER>"},
		{"spaced punctuation", "212 ~ 555 ​ 0123", "<PHONE_NUMBER>"},
		{"two national numbers", "212-555-0123 212-555-0124", "<PHONE_NUMBER>"},
		{"slash", "Tel 030-1234567/030-7654321", "Tel <PHONE_NUMBER>"},
		{"dash", "212-555-0123-212-555-0124", "<PHONE_NUMBER>"},
		{"dot", "2125550123.2125550124", "<PHONE_NUMBER>.<PHONE_NUMBER>"},
		{"parentheses", "212-555-0123(212)555-0124 ext. 12", "<PHONE_NUMBER>"},
		{"long identifier between numbers", "2125550123/2026120507001234/2125550124", "<PHONE_NUMBER>/2026120507001234/<PHONE_NUMBER>"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := Anonymize(tc.text, checkPhoneCollectors(t, tc.text, nil)); got != tc.want {
				t.Fatal("unexpected phone replacement")
			}
		})
	}
}

func TestPhoneOtherEntityPriority(t *testing.T) {
	const text = "a+12025550123!"
	for _, tc := range []struct {
		name       string
		start, end int
		want       string
	}{
		{"equal", 1, len(text) - 1, "a<SSN>!"},
		{"contains phone", 0, len(text), "<SSN>"},
		{"inside phone", 2, 5, "a<PHONE_NUMBER><SSN><PHONE_NUMBER>!"},
		{"partial left", 0, 5, "<SSN><PHONE_NUMBER>!"},
		{"partial right", 2, len(text), "a<PHONE_NUMBER><SSN>"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			f := Finding{Entity: EntitySSN, Start: tc.start, End: tc.end, Score: 0.05}
			if got := Anonymize(text, checkPhoneCollectors(t, text, []Finding{f})); got != tc.want {
				t.Fatal("overlap did not preserve both the other entity and the remaining phone range")
			}
		})
	}
	for _, tc := range []struct{ name, text, want string }{
		{"adjacent IP", "212 555 0123 198.51.100.7", "<PHONE_NUMBER> <IP_ADDRESS>"},
		{"adjacent SSN", "900-43-2378 212 555 0123", "<SSN><PHONE_NUMBER>"},
		{"adjacent card", "212-555-0123 4111 1111 1111 1111", "<PHONE_NUMBER><CREDIT_CARD>"},
		{"inside email", "212-555-0123@example.com", "<EMAIL_ADDRESS>"},
		{"local part of email", "(212) 736-5000@example.com", "<PHONE_NUMBER><EMAIL_ADDRESS>"},
		{"address then phone", "192.0.2.1/2125550123", "<IP_ADDRESS><PHONE_NUMBER>"},
		{"phone then address", "212-555-0123.10.0.0.1", "<PHONE_NUMBER><IP_ADDRESS>"},
		{"ssn then phone", "900-43-2378/2125550123", "<SSN><PHONE_NUMBER>"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			got, reason := new(FindingBudget).Redact(tc.text)
			if reason != WithinLimits || got != tc.want || scrub(tc.text) != got {
				t.Fatal("unexpected adjacent or overlapping entity replacement")
			}
		})
	}
}
