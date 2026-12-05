package recognize

import (
	"strconv"
	"strings"
	"testing"
)

// Use the same mixed corpus for each recognizer: an MB/s difference should
// reflect the recognizer, not different input sizes or only a failed gate.
func BenchmarkRecognizers(b *testing.B) {
	const entry = `Contact user@example.com, (212) 555-0123 or +44 20 7946 0958. ` +
		`Trace 987654321012345678 reached std::vector on 192.0.2.44 from 2001:db8::7. ` +
		`{"at":"2025-04-08T12:34:56.123Z","card":"4111 1111 1111 1111","ssn":"900-43-2378"} ` +
		`Check GB82WEST12345698765432; send to 3J98t1WpEZ73CNmQviecrnyiWrnqRhWNLy. ` +
		`The test used pk_test_EXAMPLEabcdefghij0123456789.` + "\n"
	text := strings.Repeat(entry, 4)
	w := wrap(text) // shared by the analyzer; not part of each recognizer's cost
	for _, tc := range []struct {
		name, input string
		find        func(string, []Finding) []Finding
	}{
		{"email", w, findEmails},
		{"phone", text, findPhones},
		{"ip", w, findIPs},
		{"card", w, findCreditCards},
		{"ssn", w, findSSNs},
		{"iban", w, findIBANs},
		{"crypto", text, findCrypto},
		{"apikey", w, findAPIKeys},
	} {
		b.Run(tc.name, func(b *testing.B) {
			if len(tc.find(tc.input, nil)) == 0 {
				b.Fatal("fixture did not produce a finding")
			}
			b.ReportAllocs()
			b.SetBytes(int64(len(text)))
			for b.Loop() {
				tc.find(tc.input, nil)
			}
		})
	}
}

// Pass precomputed findings in score order, not position order. Every pair
// has a phone-shaped local part contained in an email. Separators keep the
// neighbouring emails disjoint so rendering must also scale with the batch.
func BenchmarkAnonymize(b *testing.B) {
	const phone = "212-555-0123"
	const email = phone + "@example.org"
	const field = email + "; "
	for _, n := range []int{10, 1_000, 10_000} {
		b.Run(strconv.Itoa(n), func(b *testing.B) {
			text := strings.Repeat(field, n/2)
			findings := make([]Finding, n)
			for i := range n / 2 {
				start := i * len(field)
				findings[i] = Finding{Entity: EntityEmail, Start: start, End: start + len(email), Score: 1}
				findings[n/2+i] = Finding{Entity: EntityPhone, Start: start, End: start + len(phone), Score: 0.4}
			}
			if Anonymize(text, findings) != strings.Repeat("<EMAIL_ADDRESS>; ", n/2) {
				b.Fatal("unexpected anonymized result for overlapping findings")
			}
			b.ReportAllocs()
			b.SetBytes(int64(len(text)))
			for b.Loop() {
				Anonymize(text, findings)
			}
			b.ReportMetric(float64(n), "findings/op")
		})
	}
}
