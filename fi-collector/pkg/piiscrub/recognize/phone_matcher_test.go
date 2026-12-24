package recognize

import (
	"reflect"
	"testing"
)

// The superset is the zero value, so every caller that does not choose gets
// it, and only PhoneParity selects the parity matcher. "555-0100" separates
// the two: seven digits form a superset shape, and the parity matcher leaves
// it as Python does (golden case phone-reject-02).
func TestPhoneMatcherSelection(t *testing.T) {
	const text = "call 555-0100 now"
	superset, parity := "call <PHONE_NUMBER> now", text
	var zero PhoneMatcher
	if zero != PhoneSuperset || zero.String() != "superset" || PhoneParity.String() != "parity" {
		t.Fatal("the superset must be the zero value")
	}
	for _, tc := range []struct {
		name string
		m    PhoneMatcher
		want string
	}{
		{"superset", PhoneSuperset, superset},
		{"parity", PhoneParity, parity},
		{"out of range", PhoneMatcher(7), superset},
	} {
		t.Run(tc.name, func(t *testing.T) {
			if got := Anonymize(text, AnalyzeWith(text, tc.m)); got != tc.want {
				t.Fatal("unexpected inspection result for this matcher")
			}
			if got, reason := new(FindingBudget).RedactWith(text, tc.m); got != tc.want || reason != WithinLimits {
				t.Fatal("unexpected bounded result for this matcher")
			}
		})
	}
	// The defaults are the superset, byte for byte.
	if !reflect.DeepEqual(Analyze(text), AnalyzeWith(text, PhoneSuperset)) {
		t.Fatal("Analyze must use the superset")
	}
	if got, _ := new(FindingBudget).Redact(text); got != superset {
		t.Fatal("Redact must use the superset")
	}
	var nilBudget *FindingBudget
	if got, _ := nilBudget.RedactWith(text, PhoneParity); got != parity {
		t.Fatal("a nil budget must still apply the chosen matcher")
	}
}
