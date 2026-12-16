package recognize

import (
	"strings"
	"testing"
)

func TestIBAN(t *testing.T) {
	runScrubCases(t, []scrubCase{
		{"iban-pos-01", "DE89370400440532013000", "<IBAN_CODE>"},
		{"iban-pos-02", "GB82WEST12345698765432", "<IBAN_CODE>"},
		{"iban-pos-03", "IT60X0542811101000000123456", "<IBAN_CODE>"},
		{"iban-pos-04", "MT84MALT011000012345MTLCAST001S", "<IBAN_CODE>"},
		{"iban-grouped-01", "DE89 3704 0044 0532 0130 00", "<IBAN_CODE>"},
		{"iban-grouped-02", "DE89-3704-0044-0532-0130-00", "<IBAN_CODE>"},
		{"iban-sep-01", "DE 89 3704 0044 0532 0130 00", "DE <PHONE_NUMBER>"},
		{"iban-checksum-01", "DE89370400440532013001", "DE89370400440532013001"},
		{"iban-checksum-02", "DE00370400440532013000", "DE00370400440532013000"},
		{"iban-country-01", "UA213223130000026007233566001", "UA213223130000026007233566001"},
		{"iban-format-01", "DE5137040044053201300", "DE5137040044053201300"},
		{"iban-lower-01", "de89370400440532013000", "<IBAN_CODE>"},
		{"iban-lower-02", "Gb82West12345698765432", "<IBAN_CODE>"},
		{"iban-bound-01", "XDE89370400440532013000", "XDE89370400440532013000"},
		{"iban-bound-02", "xDE89370400440532013000", "xDE89370400440532013000"},
		{"iban-bound-03", "DE89370400440532013000X", "DE89370400440532013000X"},
		{"iban-fallback-01", "AT61 1904 3002 3457 3201 XYZ", "<IBAN_CODE> XYZ"},
		{"iban-fallback-02", "pay DE89370400440532013000 2 days", "pay <IBAN_CODE> 2 days"},
		{"iban-fallback-group2-01", "PL61 1090 1014 0000 0712 1981 2874 then", "<IBAN_CODE> then"},
		{"iban-absorb-01", "AT61 1904 3002 3457 3201 then", "AT<PHONE_NUMBER><CREDIT_CARD> then"},
		{"iban-context-01", "iban de89 3704 0044 0532 0130 00", "iban <IBAN_CODE>"},
		{"iban-fold-01", "DE89370400440532013K00", "DE89370400440532013K00"},
		{"iban-merge-space-01", "DE89370400440532013000 GB82WEST12345698765432", "<IBAN_CODE>"},
	})
}

func TestIBANLongNearMatches(t *testing.T) {
	// Many possible starts with invalid check digits, then an unbroken run
	// too long to satisfy the trailing lookahead at any allowed group end.
	run := strings.Repeat("A1B2", 1<<14)
	prefix := strings.Repeat("DE00 AB1C 2345 ", 1<<13) + "|DE00" + run + "|"
	const valid = "AT61 1904 3002 3457 3201"
	// After valid, the pattern can consume part of run but not end inside it.
	// Backtracking to the space leaves exactly the valid prefix to redact.
	text := prefix + valid + " " + run
	got := findIBANs(wrap(text), nil)
	if len(got) != 1 {
		t.Fatalf("got %d IBAN findings, want 1", len(got))
	}
	want := Finding{Entity: EntityIBAN, Start: len(prefix), End: len(prefix) + len(valid), Score: 1}
	if got[0] != want {
		t.Errorf("IBAN finding = %+v, want %+v", got[0], want)
	}
}

func TestIBANScores(t *testing.T) {
	cases := []struct {
		in   string
		want float64
	}{
		{"DE89370400440532013000", 1},
		{"de89370400440532013000", ibanScore},
		{"DE89370400440532013001", 0},
		{"UA213223130000026007233566001", 0},
		{"DE5137040044053201300", 0},
		{"DE89370400440532013K00", 0},
	}
	for _, c := range cases {
		if got := ibanValidate(c.in); got != c.want {
			t.Errorf("ibanValidate(%q) = %v, want %v", c.in, got, c.want)
		}
	}
}

func TestIBANCheckDigits(t *testing.T) {
	cases := map[string]string{
		"DE89370400440532013000": "89",
		"GB82WEST12345698765432": "82",
		"de89370400440532013000": "89",
	}
	for in, want := range cases {
		got, ok := ibanCheckDigits(in)
		if !ok || got != want {
			t.Errorf("ibanCheckDigits(%q) = %q, %v; want %q", in, got, ok, want)
		}
	}
	if _, ok := ibanCheckDigits("DE89K"); ok {
		t.Errorf("ibanCheckDigits accepted a character outside 0-9A-Z")
	}
}

func TestIBANCountryTable(t *testing.T) {
	if n := len(ibanCountryLayouts); n != 70 {
		t.Errorf("country table has %d entries, want 70", n)
	}
	cases := []boolCase{
		{"NO9386011117947", true},
		{"NO938601111794", false},
		{"DE89370400440532013000", true},
		{"DE5137040044053201300", false},
		{"MU17BOMM0101101030300200000MUR", true},
		{"de89370400440532013000", false},
		{"UA213223130000026007233566001", false},
	}
	for _, c := range cases {
		if got := ibanFormatValid(c.in); got != c.want {
			t.Errorf("ibanFormatValid(%q) = %v, want %v", c.in, got, c.want)
		}
	}
}
