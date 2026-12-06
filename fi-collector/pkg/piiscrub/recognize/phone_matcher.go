package recognize

import "fmt"

// PhoneMatcher selects the phone recognizer. The choice is made once per
// process by the operator (FI_PII_PHONE_MATCHER) and travels with each scan,
// so one process never mixes the two.
type PhoneMatcher uint8

const (
	// PhoneSuperset is the default and the zero value. It masks every 7-15
	// digit phone shape without checking that the number is assigned
	// anywhere (phone_superset.go). It masks more than the Python scrubber,
	// never less, which is why production keeps it.
	PhoneSuperset PhoneMatcher = iota
	// PhoneParity ports python-phonenumbers' PhoneNumberMatcher at leniency
	// VALID onto github.com/nyaruka/phonenumbers (phone.go). It follows the
	// Python output, so a number the Go metadata or library rejects stays
	// unmasked; see ../DIVERGENCES.md.
	PhoneParity
)

func (m PhoneMatcher) String() string {
	switch m {
	case PhoneSuperset:
		return "superset"
	case PhoneParity:
		return "parity"
	}
	return fmt.Sprintf("PhoneMatcher(%d)", int(m))
}

// find runs the selected recognizer without a budget, for Analyze. Only
// PhoneParity selects the parity matcher: any other value, including one that
// is out of range, gets the superset, which never masks less.
func (m PhoneMatcher) find(text string, other []Finding) []Finding {
	if m == PhoneParity {
		return findPhonesParity(text, other)
	}
	return findPhones(text, other)
}

// collect runs the selected recognizer under the caller's budget. A false
// result means the budget refused a candidate, or the parity matcher ran out
// of tries with candidates left, and the scan is discarded.
func (m PhoneMatcher) collect(text string, other []Finding, admit func() bool) ([]Finding, bool) {
	if m == PhoneParity {
		return collectPhonesParity(text, other, admit)
	}
	return collectPhones(text, other, admit)
}
