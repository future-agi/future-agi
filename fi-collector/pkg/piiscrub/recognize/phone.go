package recognize

// phoneFindings is the hook for PHONE_NUMBER detection.
//
// Presidio finds phone numbers with phonenumbers.PhoneNumberMatcher (regions
// US, UK, DE, FE, IL, IN, CA, BR; leniency 1; score 0.4), a library matcher
// with no regular expression of its own. No phone-number library is approved
// for this module yet, so the hook returns nil and phone numbers are not
// redacted. This is the one known case where this package redacts less than
// the Python scrubber; see DIVERGENCES.md.
//
// A replacement must return findings with Entity EntityPhone, byte offsets
// into text and a score of 0.4; Analyze de-duplicates them with the rest.
func phoneFindings(text string) []Finding {
	_ = text
	return nil
}
