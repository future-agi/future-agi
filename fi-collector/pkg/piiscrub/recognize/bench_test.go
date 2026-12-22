package recognize

import (
	"slices"
	"strconv"
	"strings"
	"testing"
)

// Use the same mixed corpus for each recognizer: an MB/s difference should
// reflect the recognizer, not different input sizes or only a failed gate.
func BenchmarkRecognizers(b *testing.B) {
	const iban = "DE89 3704 0044 0532 0130 00"
	const crypto = "bc1qw508d6qejxtdg4y5r3zarvary0c5xw7kv8f3t4"
	const entry = `Contact user@example.com, (212) 555-0123 or +44 20 7946 0958. ` +
		`Trace 987654321012345678 reached std::vector on 192.0.2.44 from 2001:db8::7. ` +
		`{"at":"2025-04-08T12:34:56.123Z","card":"4111 1111 1111 1111","ssn":"900-43-2378"} ` +
		`Check GB82WEST12345698765432; send to 3J98t1WpEZ73CNmQviecrnyiWrnqRhWNLy. ` +
		`{"billing.iban":"` + iban + `","payment.address":"` + crypto + `"} ` +
		`The test used pk_test_EXAMPLEabcdefghij0123456789.` + "\n"
	text := strings.Repeat(entry, 4)
	b.Run("collectCandidates", func(b *testing.B) {
		benchmarkCollector(b, text, contentScan.collectCandidates, map[string]string{
			EntityEmail:      "user@example.com",
			EntityPhone:      "(212) 555-0123",
			EntityIP:         "192.0.2.44",
			EntityCreditCard: "4111 1111 1111 1111",
			EntitySSN:        "900-43-2378",
			EntityIBAN:       iban,
			EntityCrypto:     crypto,
			EntityAPIKey:     "pk_test_EXAMPLEabcdefghij0123456789",
		})
	})
	b.Run("collectPhones", func(b *testing.B) {
		benchmarkCollector(b, text, func(text string, admit func() bool) ([]Finding, bool) {
			return contentScan.collectPhones(text, nil, admit)
		}, map[string]string{EntityPhone: "(212) 555-0123"})
	})
	// The parity matcher, which runs only when the operator selects it.
	b.Run("collectPhonesParity", func(b *testing.B) {
		benchmarkCollector(b, text, func(text string, admit func() bool) ([]Finding, bool) {
			return collectPhonesParity(text, nil, admit)
		}, map[string]string{EntityPhone: "(212) 555-0123"})
	})

	// Keep the inspection benchmarks for isolated per-recognizer comparisons.
	w := wrap(text) // shared by the analyzer; not part of each recognizer's cost
	for _, tc := range []struct {
		name, input string
		find        func(string, []Finding) []Finding
	}{
		{"email", w, findEmails},
		{"phone", text, findPhones},
		{"phone-parity", text, findPhonesParity},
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

func benchmarkCollector(b *testing.B, text string, collect func(string, func() bool) ([]Finding, bool), want map[string]string) {
	b.Helper()
	scan := func() []Finding {
		var budget FindingBudget // one fresh value per scan; used is also its candidate count
		found, ok := collect(text, func() bool { return budget.admit(budget.used) == WithinLimits })
		if !ok {
			b.Fatal("streaming fixture exceeded the candidate limit")
		}
		return found
	}
	found := scan()
	for entity, sample := range want {
		if !slices.ContainsFunc(found, func(f Finding) bool {
			return f.Entity == entity && text[f.Start:f.End] == sample
		}) {
			b.Fatalf("fixture did not produce the expected %s finding", entity)
		}
	}
	b.SetBytes(int64(len(text)))
	b.ReportAllocs()
	for b.Loop() {
		scan()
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
