package recognize

import (
	"strings"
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

// phoneFiller is n one-digit candidates. One digit is below the digit floor,
// so a filler candidate is neither parsed nor charged and has no split: it
// costs nothing from the budget and exactly one try of every region pass.
// That is the cheapest way to use up a pass, about two bytes per try.
func phoneFiller(n int) string {
	return strings.Repeat("1,", n)
}

// The filler is what the try tests below assume.
func TestPhoneFillerCandidates(t *testing.T) {
	const n = 5
	locs := phoneCandidateRE.FindAllStringIndex(phoneFiller(n), -1)
	if len(locs) != n {
		t.Fatalf("filler has %d candidates, want %d", len(locs), n)
	}
	for _, loc := range locs {
		if loc[1]-loc[0] != 1 {
			t.Fatal("a filler candidate is not a single digit")
		}
	}
	if phoneDigitCount("1") >= phoneDigitFloor {
		t.Fatal("a filler candidate would reach the parser")
	}
}

// Python's pass stops silently when its tries run out, between candidates
// (_find) or between the splits of one candidate (_extract_inner_match). In
// either place a candidate or split left untried refuses the scan here.
func TestPhoneParityRunsOutOfTries(t *testing.T) {
	const number = "2125550123"
	pass := func(text string, tries int) *phonePass {
		s := &phoneScan{text: text, admit: func() bool { return true }}
		return &phonePass{phoneScan: s, region: "US", tries: tries}
	}
	filler := phoneFiller(3)
	text := filler + number
	if _, _, r := pass(text, 3).find(0); r != phoneRefused {
		t.Error("a candidate after the last try was not refused")
	}
	if s, e, r := pass(text, 4).find(0); r != phoneFound || text[s:e] != number {
		t.Error("the number on the last try was not found")
	}
	// Running out at the end of the text leaves nothing unsearched.
	if _, _, r := pass(filler, 3).find(0); r != phoneNone {
		t.Error("filler with no candidate after it was refused")
	}
	// "9 9 2125550123" is one candidate, and twelve digits are not a valid US
	// number. Its white-space splits try "9" (the text before the first
	// split), "9" and then the number, so two tries stop short of the number
	// and three find it. find alone would not notice the untried split: the
	// text ends with this candidate.
	split := "9 9 " + number
	if pass(split, 1).verify(split) {
		t.Fatal("assumption: the whole candidate is not a valid US number")
	}
	if _, _, r := pass(split, 2).find(0); r != phoneRefused {
		t.Error("an untried split was not refused")
	}
	if s, e, r := pass(split, 3).find(0); r != phoneFound || split[s:e] != number {
		t.Error("the number in the last split was not found")
	}
}

// End to end at the real limit. phoneMaxTries filler candidates use up the US
// pass before a valid number; Python returns that text unchanged. Ingest
// masks the whole value as a per-value refusal instead, and Analyze, which
// has no refusal result and runs without the limit, reports the number. One
// filler candidate fewer leaves the US pass its last try for the number. The
// default superset has no try limit and masks the number as before. The
// inputs are about 131 KB, the smallest that reach the limit. The parity
// scans make about fifteen region passes in all, each running a dozen small
// patterns on each of the 65,535 filler candidates; the candidate pattern
// itself runs once per position per scan.
func TestPhoneParityTryLimitFailsClosed(t *testing.T) {
	const number = "2125550123"
	over := phoneFiller(phoneMaxTries) + number
	under := phoneFiller(phoneMaxTries-1) + number

	if got, reason := new(FindingBudget).RedactWith(over, PhoneParity); got != UnscannableValue || reason != ValueLimit {
		t.Fatal("a number after the try limit was not masked as unscannable")
	}
	if got := Anonymize(over, AnalyzeWith(over, PhoneParity)); got != phoneFiller(phoneMaxTries)+"<PHONE_NUMBER>" {
		t.Fatal("Analyze missed the number after the try limit")
	}

	// Only the number is charged: the filler never reaches the budget.
	b := new(FindingBudget)
	if got, reason := b.RedactWith(under, PhoneParity); got != phoneFiller(phoneMaxTries-1)+"<PHONE_NUMBER>" || reason != WithinLimits || b.used != 1 {
		t.Fatalf("the number on the last try was not masked (%d candidates charged)", b.used)
	}

	if got, reason := new(FindingBudget).Redact(over); got != phoneFiller(phoneMaxTries)+"<PHONE_NUMBER>" || reason != WithinLimits {
		t.Fatal("the superset output changed")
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
