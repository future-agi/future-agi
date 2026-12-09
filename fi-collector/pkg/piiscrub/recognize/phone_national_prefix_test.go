package recognize

import (
	"testing"

	"github.com/nyaruka/phonenumbers"
)

// The whole rule must be the first group, optionally in brackets. The
// library's own pattern matches anywhere in the rule, which is the defect.
func TestPhoneFirstGroupOnly(t *testing.T) {
	for _, tc := range []struct {
		rule string
		want bool
	}{
		{"", true},
		{"$1", true},
		{"($1)", true},
		{"($1", true},
		{"$1)", true},
		{"0$1", false},
		{"(0$1)", false},
		{"0 ($1)", false},
		{"8 $1", false},
		{"$1 0", false},
	} {
		if got := phoneFirstGroupOnly(tc.rule); got != tc.want {
			t.Errorf("phoneFirstGroupOnly(%q) = %v, want %v", tc.rule, got, tc.want)
		}
	}
	if !phonenumbers.FIRST_GROUP_ONLY_PREFIX_PATTERN.MatchString("0$1") {
		t.Error("the library's first-group pattern no longer accepts 0$1; recheck whether the port is still needed")
	}
}

func phoneTestString(s string) *string { return &s }

// phoneTestMetadata is a region with 8-digit national numbers (9 with the
// prefix) and one format whose national-prefix rule is the argument.
func phoneTestMetadata(rule string, optional bool) *phonenumbers.PhoneMetadata {
	return &phonenumbers.PhoneMetadata{
		Id:                       phoneTestString("ZZ"),
		GeneralDesc:              &phonenumbers.PhoneNumberDesc{NationalNumberPattern: phoneTestString(`[1-9]\d{7}`)},
		NationalPrefixForParsing: phoneTestString("0"),
		NumberFormat: []*phonenumbers.NumberFormat{{
			Pattern:                              phoneTestString(`(\d{2})(\d{6})`),
			Format:                               phoneTestString("$1 $2"),
			LeadingDigitsPattern:                 []string{"[1-9]"},
			NationalPrefixFormattingRule:         phoneTestString(rule),
			NationalPrefixOptionalWhenFormatting: &optional,
		}},
	}
}

// Each formatting rule against the same number written with and without the
// national prefix, on synthetic metadata so that the logic does not depend on
// the shipped numbering plans.
func TestPhoneNationalPrefixRules(t *testing.T) {
	const national = "30123456"
	for _, tc := range []struct {
		name     string
		rule     string
		optional bool
		raw      string
		want     bool
	}{
		{"required and present", "0$1", false, "030 123456", true},
		{"required and missing", "0$1", false, "30 123456", false},
		{"required, present, other digits", "0$1", false, "０３０ １２３４５６", true},
		{"optional and missing", "0$1", true, "30 123456", true},
		{"brackets only", "($1)", false, "30 123456", true},
		{"first group only", "$1", false, "30 123456", true},
		{"no rule", "", false, "30 123456", true},
		{"prefix inside brackets", "(0$1)", false, "(030) 123456", true},
		{"prefix inside brackets missing", "(0$1)", false, "(30) 123456", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := phoneNationalPrefixPresent(phoneTestMetadata(tc.rule, tc.optional), national, tc.raw); got != tc.want {
				t.Fatalf("got %v, want %v", got, tc.want)
			}
		})
	}
	// A number no format applies to has no rule to require the prefix.
	md := phoneTestMetadata("0$1", false)
	md.NumberFormat[0].LeadingDigitsPattern = []string{"9"}
	if !phoneNationalPrefixPresent(md, national, "30 123456") {
		t.Error("a number without a matching format must not need a prefix")
	}
	if !phoneNationalPrefixPresent(phoneTestMetadata("0$1", false), "3012345", "3012345") {
		t.Error("a number the format pattern does not match must not need a prefix")
	}
}

// Stripping follows the library: the prefix must match at the start, and a
// number that is viable as written must stay viable once stripped, or once
// rewritten by the transform rule when the prefix's last group took part.
func TestPhoneStripsNationalPrefix(t *testing.T) {
	md := &phonenumbers.PhoneMetadata{
		Id:                          phoneTestString("ZZ"),
		GeneralDesc:                 &phonenumbers.PhoneNumberDesc{NationalNumberPattern: phoneTestString(`\d{9}`)},
		NationalPrefixForParsing:    phoneTestString("0(9)?"),
		NationalPrefixTransformRule: phoneTestString("$1"),
	}
	for _, tc := range []struct {
		number string
		want   bool
	}{
		{"", false},
		{"123456789", false}, // no prefix
		{"0123456789", true}, // not viable as written, so any strip counts
		{"012345678", false}, // viable as written, eight digits once stripped
		{"0912345678", true}, // transform: not viable as written
		{"091234567", false}, // transform: viable as written, "91234567" is not
	} {
		if got := phoneStripsNationalPrefix(tc.number, md); got != tc.want {
			t.Errorf("phoneStripsNationalPrefix(%q) = %v, want %v", tc.number, got, tc.want)
		}
	}
	plain := &phonenumbers.PhoneMetadata{
		Id:          phoneTestString("ZZ"),
		GeneralDesc: &phonenumbers.PhoneNumberDesc{NationalNumberPattern: phoneTestString(`\d{9}`)},
	}
	if phoneStripsNationalPrefix("0123456789", plain) {
		t.Error("a region without national_prefix_for_parsing has no prefix to strip")
	}
}

// US, DE and IN numbers written with and without the national prefix, parsed
// and checked with the shipped metadata. A number written with its country
// code always passes. Otherwise it passes when its prefix is written or its
// format does not require one. Where a case pins whether the format requires
// the prefix, it checks that first, so a numbering-plan update fails with a
// message about the assumption rather than about the port.
func TestPhoneNationalPrefixShippedMetadata(t *testing.T) {
	for _, tc := range []struct {
		name, region, input string
		// written is whether the input starts with the national prefix.
		written bool
		// requires is "yes" or "no" for whether the format chosen for the
		// number makes the national prefix mandatory, or "" where the test
		// takes it from the metadata.
		requires string
	}{
		// US formats do not need the prefix (1); written with it, the parser
		// reads the 1 as the country code and the check passes outright.
		{"US without prefix", "US", "650 253 0000", false, "no"},
		{"US with prefix", "US", "1 650 253 0000", true, "no"},
		// A Berlin number (the metadata's example number for DE) needs its 0
		// when written nationally: the case the library gets wrong.
		{"DE with prefix", "DE", "030 123456", true, "yes"},
		{"DE without prefix", "DE", "30 123456", false, "yes"},
		// An Indian mobile number from the library's own tests. Whether its
		// format makes the 0 optional is left to the metadata; written with
		// the 0 it passes either way.
		{"IN without prefix", "IN", "79999 99543", false, ""},
		{"IN with prefix", "IN", "079999 99543", true, ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			number, err := phonenumbers.ParseAndKeepRawInput(tc.input, tc.region)
			if err != nil || !phonenumbers.IsValidNumber(number) {
				t.Fatal("assumption: the shipped metadata parses this as a valid number")
			}
			want := true
			if number.GetCountryCodeSource() == phonenumbers.PhoneNumber_FROM_DEFAULT_COUNTRY {
				md := phoneMetadataForRegion(phonenumbers.GetRegionCodeForCountryCode(int(number.GetCountryCode())))
				if md == nil {
					t.Fatal("assumption: the region has metadata")
				}
				f := phoneFormatForNumber(md.GetNumberFormat(), phonenumbers.GetNationalSignificantNumber(number))
				rule := f.GetNationalPrefixFormattingRule()
				requires := f != nil && rule != "" && !f.GetNationalPrefixOptionalWhenFormatting() && !phoneFirstGroupOnly(rule)
				if tc.requires != "" && requires != (tc.requires == "yes") {
					t.Fatalf("assumption: the shipped format for this number requires the prefix: %s (rule %q)", tc.requires, rule)
				}
				want = tc.written || !requires
			}
			if got := phoneNationalPrefixPresentIfRequired(number); got != want {
				t.Fatalf("national prefix check = %v, want %v", got, want)
			}
			// The library's check accepts every one of these numbers: the
			// defect the port replaces.
			if !want && !phonenumbers.IsNationalPrefixPresentIfRequired(number) {
				t.Error("the library's check now rejects this number; recheck whether the port is still needed")
			}
		})
	}
}
