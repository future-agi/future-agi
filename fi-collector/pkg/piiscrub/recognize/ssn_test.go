package recognize

import "testing"

func TestSSN(t *testing.T) {
	runScrubCases(t, []scrubCase{
		{"ssn-pos-01", "my number 900-43-2378 ok", "my number <SSN> ok"},
		{"ssn-pos-02", "900 43 2378", "<SSN>"},
		{"ssn-pos-dot-01", "ref 900.43.2378 ok", "ref <SSN> ok"},
		{"ssn-weak-01", "order 900432378 shipped", "order <SSN> shipped"},
		{"ssn-weak-02", "90043-2378", "<SSN>"},
		{"ssn-weak-03", "900-432378", "<SSN>"},
		{"ssn-weak-04", "zip 94107-1234", "zip <SSN>"},
		{"ssn-invalid-01", "900-43.2378", "<PHONE_NUMBER>"},
		{"ssn-invalid-02", "111-11-1111", "<PHONE_NUMBER>"},
		{"ssn-invalid-03", "900-00-2378", "<PHONE_NUMBER>"},
		{"ssn-invalid-04", "000-43-2378", "<PHONE_NUMBER>"},
		{"ssn-invalid-05", "123-45-6789", "<PHONE_NUMBER>"},
		{"ssn-invalid-06", "987-65-4320", "<PHONE_NUMBER>"},
		{"ssn-invalid-07", "900-43-0000", "<PHONE_NUMBER>"},
		{"ssn-invalid-08", "666-43-2378", "<PHONE_NUMBER>"},
		{"ssn-prefix-near-01", "987-65-4312", "<SSN>"},
		{"ssn-boundary-01", "x900-43-2378", "x<PHONE_NUMBER>"},
		{"ssn-unicode-01", "é900-43-2378", "é<PHONE_NUMBER>"},
		{"ssn-context-01", "my ssn is 900432378", "my ssn is <SSN>"},
		{"ssn-context-02", "my ssn is 900-43-2378", "my ssn is <SSN>"},
		{"ssn-merge-space-01", "900-43-2378 900-43-2379", "<SSN>"},
		{"phone-ssn-overlap-01", "900-55-0123", "<SSN>"},
		{"mixed-partial-overlap-01", "3056 9309 025 904 43 2378", "<CREDIT_CARD><SSN>"},
	})
}

func TestSSNInvalid(t *testing.T) {
	cases := []boolCase{
		{"900-43-2378", false},
		{"900 43 2378", false},
		{"900-43.2378", true},
		{"900 43-2378", true},
		{"111-11-1111", true},
		{"900-00-2378", true},
		{"900-43-0000", true},
		{"90000-2378", true},
		{"000-43-2378", true},
		{"666-43-2378", true},
		{"123456789", true},
		{"987654320", true},
		{"078051120", true},
		{"987654312", false},
	}
	for _, c := range cases {
		if got := ssnInvalid(c.in); got != c.want {
			t.Errorf("ssnInvalid(%q) = %v, want %v", c.in, got, c.want)
		}
	}
}
