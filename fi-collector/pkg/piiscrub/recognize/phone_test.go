package recognize

import (
	"testing"

	"github.com/nyaruka/phonenumbers"
)

// These tests cover the parity matcher (phone.go). The default superset
// recognizer has its own in phone_superset_test.go.

// runParityScrubCases is runScrubCases with the parity matcher selected, on
// both the inspection and the bounded ingest path.
func runParityScrubCases(t *testing.T, cases []scrubCase) {
	t.Helper()
	for _, c := range cases {
		t.Run(c.name, func(t *testing.T) {
			if got := Anonymize(c.in, AnalyzeWith(c.in, PhoneParity)); got != c.want {
				t.Fatal("unexpected analysis or anonymization")
			}
			if got, reason := new(FindingBudget).RedactWith(c.in, PhoneParity); got != c.want || reason != WithinLimits {
				t.Fatal("bounded scan differs from expected anonymization")
			}
		})
	}
}

// Golden-corpus cases (ids as in testdata/golden) that depend only on North
// American and UK drama-range numbers, then matcher rules that hold for any
// metadata: filters, neighbouring characters, splits and extensions.
func TestPhoneParity(t *testing.T) {
	runParityScrubCases(t, []scrubCase{
		{"phone-us-01", "212-555-0123", "<PHONE_NUMBER>"},
		{"phone-us-02", "(212) 555-0123", "<PHONE_NUMBER>"},
		{"phone-us-03", "2125550123", "<PHONE_NUMBER>"},
		{"phone-us-04", "+1 212 555 0123", "<PHONE_NUMBER>"},
		{"phone-ca-01", "416-555-0123", "<PHONE_NUMBER>"},
		{"phone-uk-01", "+44 20 7946 0958", "<PHONE_NUMBER>"},
		{"phone-reject-02", "555-0100", "555-0100"},
		{"phone-adj-01", "tel:2125550123", "tel:<PHONE_NUMBER>"},
		{"phone-adj-02", "x2125550123", "x2125550123"},
		{"phone-adj-03", "é2125550123", "é2125550123"},
		{"phone-context-02", "Reach me at 212-555-0123", "Reach me at <PHONE_NUMBER>"},
		{"phone-merge-space-01", "212-555-0123 212-555-0124", "<PHONE_NUMBER>"},
		{"phone-negative-date-01", "released on 2026-12-05 at 07:00", "released on 2026-12-05 at 07:00"},
		{"phone-negative-order-id-01", "order 2026120507001234 shipped", "order 2026120507001234 shipped"},
		{"phone-negative-version-01", "upgrade to version 1.63.0.2026", "upgrade to version 1.63.0.2026"},
		{"ssn-boundary-02", "9005550123", "<PHONE_NUMBER>"},
		{"mixed-contained-01", "mail 212-555-0123@example.com now", "mail <EMAIL_ADDRESS> now"},
		{"mixed-multi-01", "From user@example.com via 192.0.2.44 at 212-555-0142", "From <EMAIL_ADDRESS> via <IP_ADDRESS> at <PHONE_NUMBER>"},
		{"value-json-trailing-comma-01", `{"phone": 2125550123,}`, `{"phone": <PHONE_NUMBER>,}`},

		{"currency before", "$2125550123", "$2125550123"},
		{"percent after", "2125550123%", "2125550123%"},
		{"slash date", "due 12/31/2024", "due 12/31/2024"},
		{"time stamp", "at 2012-01-02 08:00", "at 2012-01-02 08:00"},
		{"split on slash", "212-555-0123/212-555-0124", "<PHONE_NUMBER>/<PHONE_NUMBER>"},
		{"extension", "Call 212-555-0123 ext. 123 now", "Call <PHONE_NUMBER> now"},
		{"upper-case extension", "Call 212-555-0123 EXT. 123 now", "Call <PHONE_NUMBER> now"},
		{"fullwidth", "＋１　（２１２）５５５‐０１２３", "<PHONE_NUMBER>"},
	})
}

// The corpus cases of the other recognizers' tests whose output depends on
// the phone matcher. The superset rows in those tests mask more; here each
// output is Python's, as the parity golden test requires.
func TestPhoneParityNextToOtherEntities(t *testing.T) {
	runParityScrubCases(t, []scrubCase{
		{"cc-lookahead-01", "1000000000009", "1000000000009"},
		{"cc-sep-01", "4111  1111 1111 1111", "4111  1111 1111 1111"},
		{"cc-trailing-01", "4111 1111 1111 1111 111", "<CREDIT_CARD> 111"},
		{"crypto-eth-01", "0x5aAeb6053F3E94C9b9A09f33669435E7Ef1BeAed", "0x5aAeb6053F3E94C9b9A09f33669435E7Ef1BeAed"},
		{"iban-sep-01", "DE 89 3704 0044 0532 0130 00", "DE 89 3704 0044 0532 0130 00"},
		{"iban-absorb-01", "AT61 1904 3002 3457 3201 then", "AT61 <CREDIT_CARD> then"},
		{"ipv4-nomatch-03", "host 192.0.2.256", "host 192.0.2.256"},
		{"ipv4-extra-octet-01", "192.0.2.1.5", "<IP_ADDRESS>.5"},
		{"ipv4-leading-zero-01", "host 192.0.2.001", "host 192.0.2.001"},
		{"ssn-invalid-01", "900-43.2378", "900-43.2378"},
		{"ssn-invalid-02", "111-11-1111", "111-11-1111"},
		{"ssn-invalid-03", "900-00-2378", "900-00-2378"},
		{"ssn-invalid-04", "000-43-2378", "000-43-2378"},
		{"ssn-invalid-05", "123-45-6789", "123-45-6789"},
		{"ssn-invalid-06", "987-65-4320", "987-65-4320"},
		{"ssn-invalid-07", "900-43-0000", "900-43-0000"},
		{"ssn-invalid-08", "666-43-2378", "666-43-2378"},
		{"ssn-boundary-01", "x900-43-2378", "x900-43-2378"},
		{"ssn-unicode-01", "é900-43-2378", "é900-43-2378"},
	})
}

// Seven region passes parse each candidate, but its span costs one unit.
func TestPhoneParityChargesEachCandidateOnce(t *testing.T) {
	admits := 0
	count := func() bool { admits++; return true }
	found, ok := collectPhonesParity("call 2125550123 or 2125550124", nil, count)
	if !ok || len(found) != 2 || admits != 2 {
		t.Fatalf("got %d findings for %d admitted candidates, want 2 and 2", len(found), admits)
	}
	// Digit runs shorter than any national number are never parsed.
	admits = 0
	if found, ok := collectPhonesParity("1, 2, 3", nil, count); !ok || len(found) != 0 || admits != 0 {
		t.Fatal("a candidate too short to be valid was charged")
	}
	if found, ok := collectPhonesParity("call 2125550123", nil, func() bool { return false }); ok || found != nil {
		t.Fatal("a refused candidate must discard the scan")
	}
}

// The floor comes from the metadata. phoneMinNationalLength falls back to
// MIN_LENGTH_FOR_NSN when it cannot read the metadata, and no region allows
// numbers that short, so a floor equal to it means the metadata was not
// read. Several regions have seven-digit numbers, so a larger floor than
// seven means the possible lengths were misread.
func TestPhoneDigitFloor(t *testing.T) {
	if phoneDigitFloor <= phonenumbers.MIN_LENGTH_FOR_NSN || phoneDigitFloor > 7 {
		t.Fatalf("digit floor %d is outside (%d, 7]", phoneDigitFloor, phonenumbers.MIN_LENGTH_FOR_NSN)
	}
}

func TestPhoneTrimEnd(t *testing.T) {
	for _, tc := range []struct{ in, want string }{
		{"212-555-0123 )", "212-555-0123"},
		{"212-555-0123 ", "212-555-0123"},
		{"503#", "503#"},
		{"12_", "12"},
		{"５５５‐", "５５５"},
		{" - ", ""},
	} {
		if got := phoneTrimEnd(tc.in); got != tc.want {
			t.Errorf("phoneTrimEnd(%q) = %q, want %q", tc.in, got, tc.want)
		}
	}
}

// The parity matcher's VALID check uses our national-prefix check, not the
// library's (which never fails): a German national number written without
// its 0 is refused for the DE pass, and the same number with the 0 is
// accepted.
func TestPhoneParityVerifyNeedsTheNationalPrefix(t *testing.T) {
	without, err := phonenumbers.ParseAndKeepRawInput("30 123456", "DE")
	if err != nil || !phonenumbers.IsValidNumber(without) || !phonenumbers.IsNationalPrefixPresentIfRequired(without) {
		t.Fatal("assumption: the shipped metadata parses this as valid and the library's check accepts it")
	}
	pass := &phonePass{phoneScan: &phoneScan{}, region: "DE"}
	if pass.verify("30 123456") {
		t.Error("DE number without its national prefix accepted")
	}
	if !pass.verify("030 123456") {
		t.Error("DE number with its national prefix refused")
	}
}
