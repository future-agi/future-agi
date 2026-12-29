package piiscrub

import (
	"encoding/json"
	"os"
	"path/filepath"
	"slices"
	"sort"
	"strings"
	"testing"

	"github.com/future-agi/future-agi/fi-collector/pkg/piiscrub/recognize"
)

// goldenPhoneMatchers are the phone recognizers every golden test runs with:
// the default superset and the parity matcher behind FI_PII_PHONE_MATCHER.
var goldenPhoneMatchers = [...]PhoneMatcher{PhoneSuperset, PhoneParity}

type goldenRange struct {
	from, to int
	reason   string
}

// goldenExtraPhones are the superset matcher's exceptions. Each exception is
// exactly one additional phone token in place of a literal byte range. Pin
// its bounds in the INPUT, not the rendered text: this lets the test prove
// that no Python replacement was removed or relabelled.
var goldenExtraPhones = map[string]goldenRange{
	"cc-lookahead-01": {0, 13, "The excluded card prefix is still a 13-digit phone shape."},
	"cc-sep-01":       {0, 20, "Space-separated groups contain overlapping phone shapes."},
	"cc-trailing-01":  {19, 23, "The phone window extends past the card into the trailing digit group."},
	"crypto-eth-01":   {24, 32, "An eight-digit run inside the alphanumeric identifier matches a phone shape."},
	"iban-absorb-01":  {2, 5, "The phone window starts before the card and masks the leading digit group."},
	"iban-sep-01":     {3, 28, "Space-separated groups contain overlapping phone shapes."},
	"phone-adj-02":    {1, 11, "A preceding letter does not exclude a phone shape."},
	"phone-adj-03":    {2, 12, "A preceding letter does not exclude a phone shape."},
	"phone-reject-02": {0, 8, "Seven digits suffice without a regional validity check."},
	"ssn-boundary-01": {1, 12, "A preceding letter does not exclude a phone shape."},
	"ssn-invalid-01":  {0, 11, "Nine digits still form a phone shape after SSN validation declines them."},
	"ssn-invalid-02":  {0, 11, "Nine digits still form a phone shape after SSN validation declines them."},
	"ssn-invalid-03":  {0, 11, "Nine digits still form a phone shape after SSN validation declines them."},
	"ssn-invalid-04":  {0, 11, "Nine digits still form a phone shape after SSN validation declines them."},
	"ssn-invalid-05":  {0, 11, "Nine digits still form a phone shape after SSN validation declines them."},
	"ssn-invalid-06":  {0, 11, "Nine digits still form a phone shape after SSN validation declines them."},
	"ssn-invalid-07":  {0, 11, "Nine digits still form a phone shape after SSN validation declines them."},
	"ssn-invalid-08":  {0, 11, "Nine digits still form a phone shape after SSN validation declines them."},
	"ssn-unicode-01":  {2, 13, "A preceding letter does not exclude a phone shape."},

	"ipv4-extra-octet-01":       {9, 11, "The dotted phone shape extends past the address into the last digit group."},
	"ipv4-leading-zero-01":      {5, 16, "The dotted groups form a phone shape, not a valid IPv4 address."},
	"ipv4-nomatch-03":           {5, 16, "The dotted groups form a phone shape, not a valid IPv4 address."},
	"phone-negative-dotted-01":  {17, 20, "The dotted phone shape extends past the address into the last digit group."},
	"phone-negative-version-01": {19, 30, "A version label does not exclude a dotted phone shape."},
}

// goldenParityExtraPhones are the parity matcher's exceptions: phone-metadata
// divergences, numbers that Go's library metadata (nyaruka/phonenumbers
// v1.5.0) accepts and Python's phonenumbers 9.0.26 does not, in the same
// pinned form. Every other case, phone numbers included, must match the
// reference exactly; none is listed today (see DIVERGENCES.md).
var goldenParityExtraPhones = map[string]goldenRange{}

func goldenExtraPhonesFor(phone PhoneMatcher) map[string]goldenRange {
	if phone == PhoneParity {
		return goldenParityExtraPhones
	}
	return goldenExtraPhones
}

type goldenInputs struct {
	Strings []struct {
		ID   string `json:"id"`
		Text string `json:"text"`
	} `json:"strings"`
}

type goldenFinding struct {
	EntityType string `json:"entity_type"`
	ByteStart  int    `json:"byte_start"`
	ByteEnd    int    `json:"byte_end"`
}

type goldenExpected struct {
	Strings map[string]struct {
		Scrubbed *string         `json:"scrubbed"`
		Findings []goldenFinding `json:"findings"`
		Raises   string          `json:"raises"`
	} `json:"strings"`
}

func goldenLoad(t *testing.T, name string, v any) {
	t.Helper()
	data, err := os.ReadFile(filepath.Join("testdata", "golden", name))
	if err != nil {
		t.Fatalf("cannot read %s", name)
	}
	if err := json.Unmarshal(data, v); err != nil {
		t.Fatalf("cannot parse %s", name)
	}
}

// Superset: non-phone analyzer spans must still match in both directions. A
// Python phone finding can instead be covered by a different winning
// replacement (the email local part in mixed-contained-01). Check original
// byte ranges, independently of the byte-exact check on the final tokens and
// literal text.
func goldenCheckSupersetFindings(t *testing.T, text string, expected []goldenFinding) []recognize.Finding {
	t.Helper()
	found := recognize.AnalyzeWith(text, PhoneSuperset)
	sort.Slice(found, func(i, j int) bool { return found[i].Start < found[j].Start })
	var nonPhone []goldenFinding
	for _, f := range found {
		if f.Entity != recognize.EntityPhone {
			nonPhone = append(nonPhone, goldenFinding{f.Entity, f.Start, f.End})
		}
	}
	for _, f := range expected {
		if f.ByteStart < 0 || f.ByteStart >= f.ByteEnd || f.ByteEnd > len(text) {
			t.Fatal("invalid reference finding range")
		}
		if f.EntityType != recognize.EntityPhone {
			i := slices.Index(nonPhone, f)
			if i < 0 {
				t.Fatal("missing non-phone finding at reference byte offsets")
			}
			nonPhone = slices.Delete(nonPhone, i, i+1)
			continue
		}
		covered := f.ByteStart
		for _, g := range found {
			if g.Start > covered {
				break
			}
			covered = max(covered, g.End)
		}
		if covered < f.ByteEnd {
			t.Fatal("a reference phone finding is not completely covered")
		}
	}
	if len(nonPhone) != 0 {
		t.Fatal("unexpected non-phone finding")
	}
	return found
}

// Parity: analyzer spans must match the reference in both directions, phone
// numbers included: the parity matcher runs the same matcher at the same
// leniency over the same regions. A listed divergence permits exactly one
// additional Go phone finding at its pinned range. Check original byte
// ranges, independently of the byte-exact check on the final tokens and
// literal text.
func goldenCheckParityFindings(t *testing.T, text string, expected []goldenFinding, extra *goldenRange) []recognize.Finding {
	t.Helper()
	found := recognize.AnalyzeWith(text, PhoneParity)
	sort.Slice(found, func(i, j int) bool { return found[i].Start < found[j].Start })
	var got []goldenFinding
	for _, f := range found {
		got = append(got, goldenFinding{f.Entity, f.Start, f.End})
	}
	for _, f := range expected {
		if f.ByteStart < 0 || f.ByteStart >= f.ByteEnd || f.ByteEnd > len(text) {
			t.Fatal("invalid reference finding range")
		}
		i := slices.Index(got, f)
		if i < 0 {
			t.Fatalf("missing %s finding at reference byte offsets", f.EntityType)
		}
		got = slices.Delete(got, i, i+1)
	}
	if extra != nil {
		if i := slices.Index(got, goldenFinding{recognize.EntityPhone, extra.from, extra.to}); i >= 0 {
			got = slices.Delete(got, i, i+1)
		}
	}
	if len(got) != 0 {
		t.Fatalf("unexpected %s finding", got[0].EntityType)
	}
	return found
}

func TestGoldenStrings(t *testing.T) {
	for _, phone := range goldenPhoneMatchers {
		t.Run(phone.String(), func(t *testing.T) { goldenStrings(t, phone) })
	}
}

func goldenStrings(t *testing.T, phone PhoneMatcher) {
	var inputs goldenInputs
	var expected goldenExpected
	goldenLoad(t, "inputs.json", &inputs)
	goldenLoad(t, "expected.json", &expected)
	if len(inputs.Strings) == 0 || len(inputs.Strings) != len(expected.Strings) {
		t.Fatal("inconsistent strings corpus size")
	}
	extras := goldenExtraPhonesFor(phone)
	seen := make(map[string]bool)
	for _, in := range inputs.Strings {
		if seen[in.ID] {
			t.Fatal("duplicate strings input id")
		}
		seen[in.ID] = true
		t.Run(in.ID, func(t *testing.T) {
			exp, ok := expected.Strings[in.ID]
			if !ok || exp.Scrubbed == nil || exp.Raises != "" {
				t.Fatal("missing reference output")
			}
			got, err := NewCacheWithPhoneMatcher(nil, phone).ScanText(in.Text, true)
			if err != nil {
				t.Fatal("strict scan failed")
			}
			extra, listed := extras[in.ID]
			var found []recognize.Finding
			if phone == PhoneParity {
				var pinned *goldenRange
				if listed {
					pinned = &extra
				}
				found = goldenCheckParityFindings(t, in.Text, exp.Findings, pinned)
			} else {
				found = goldenCheckSupersetFindings(t, in.Text, exp.Findings)
			}
			if !listed {
				if got != *exp.Scrubbed {
					t.Fatal("output differs from the reference")
				}
				return
			}
			if got == *exp.Scrubbed {
				t.Fatal("output now matches the reference; remove this exception")
			}
			if extra.reason == "" || extra.from < 0 || extra.from >= extra.to || extra.to > len(in.Text) {
				t.Fatal("invalid extra phone range or reason")
			}
			for _, f := range exp.Findings {
				if f.ByteEnd > extra.from && f.ByteStart < extra.to {
					t.Fatal("additional replacement would intersect a reference finding")
				}
			}
			// Locate the same, unique literal in Python's final output. It
			// contains digits (which no token contains), and cannot cross a
			// token boundary. Keep every byte on either side, including tokens.
			raw := in.Text[extra.from:extra.to]
			if !strings.ContainsAny(raw, "0123456789") || strings.ContainsAny(raw, "<>") {
				t.Fatal("invalid extra phone literal")
			}
			// The digits can repeat inside a card token's original range.
			// Pin the actual additional finding to this exact input range.
			if !slices.ContainsFunc(found, func(f recognize.Finding) bool {
				return f.Entity == recognize.EntityPhone && f.Start == extra.from && f.End == extra.to
			}) || strings.Count(*exp.Scrubbed, raw) != 1 {
				t.Fatal("additional replacement does not identify a unique literal range")
			}
			if got != strings.Replace(*exp.Scrubbed, raw, "<PHONE_NUMBER>", 1) {
				t.Fatal("output is not the documented additional phone replacement")
			}
		})
	}
	for id := range extras {
		if !seen[id] {
			t.Errorf("missing allowlisted case %s", id)
		}
	}
}

// Explicit whole-input checks: removing a Unicode fixture or narrowing the
// reference together with the implementation must not silently retire a gate.
func TestGoldenUnicodeTokens(t *testing.T) {
	var inputs goldenInputs
	goldenLoad(t, "inputs.json", &inputs)
	for _, phone := range goldenPhoneMatchers {
		for id, token := range map[string]string{
			"cc-fullwidth-01":  "<CREDIT_CARD>",
			"email-unicode-01": "<EMAIL_ADDRESS>",
			"email-unicode-02": "<EMAIL_ADDRESS>",
		} {
			t.Run(phone.String()+"/"+id, func(t *testing.T) {
				for _, in := range inputs.Strings {
					if in.ID == id {
						got, err := NewCacheWithPhoneMatcher(nil, phone).ScanText(in.Text, true)
						if err != nil || got != token {
							t.Fatal("expected a single token covering the entire input")
						}
						return
					}
				}
				t.Fatal("missing Unicode fixture")
			})
		}
	}
}
