package pii

import (
	"context"
	"math/rand/v2"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Each text, and what is left of it when phone numbers and IBANs are masked.
func TestNumbersOfOtherCountries(t *testing.T) {
	g := New(map[string]interface{}{"entities": []interface{}{"phone", "iban"}, "remediation": "redact", "international_formats": true})
	const phone, iban = "[REDACTED:phone]", "[REDACTED:iban]"
	for text, want := range map[string]string{
		"phone +34 612 345 678 and (415) 555-0132": "phone " + phone + " and " + phone,
		"+34612345678":                                         phone,
		"tel:+4915123456789":                                   "tel:" + phone,
		"+49 151 23456789.":                                    phone + ".",
		"+44 20 7946 0958 or +44 (0)20 7946 0958":              phone + " or " + phone,
		"+44 207 946 0958":                                     phone, // a part of it has the form of a US number
		"+47 22 12 34 56, +45 32-12-34-56":                     phone + ", " + phone,
		"+33.1.23.45.67.89":                                    phone,
		"+91\u00a098765\u00a043210":                            phone,
		"(+34) 612 345 678":                                    "(" + phone,
		"+298 123456":                                          phone, // nine digits
		"+352 261 234 or +252612345":                           phone + " or " + phone,
		"+298 123 456, +376312345, +597 421 234":               phone + ", " + phone + ", " + phone,
		"+46 8 123 456":                                        phone,
		"+34 900 100 000":                                      phone,
		"+82 10-2000-0000, +33 1.23.45.67.89, +44.20.79460958": phone + ", " + phone + ", " + phone,
		"+20 10 1234 5678, +2010-1234-5678, +20 2 2345 6789":   phone + ", " + phone + ", " + phone, // Egypt's
		// Almost a date: another year, month 13 and 00, day 32 and 00, two signs, more digits.
		"+4930-12-26 3456, +2010-13-26 4567, +2010-00-26 4567": phone + ", " + phone + ", " + phone,
		"+2010-12-32 4567, +2010-12-00 4567, +2010-12/26 4567": phone + ", " + phone + ", " + phone,
		"+2010-12-264567": phone,
		"+49 30 / 1234567, +49 30 - 1234567, +49 30\u20131234567":  phone + ", " + phone + ", " + phone,
		"+44 20 7946 0958x204 or (0044) 20":                        phone + "x204 or (0044) 20",
		"++34 612 345 678":                                         "+" + phone,
		"+49 30 1234.5678, +44 20 7946.0958":                       phone + ", " + phone,
		"+44 020 7946 0958, +1 (415) 555-0132":                     phone + ", " + phone,
		"+34 612 345 678 24/7, +34 612 345 678 2026-12-26":         phone + " 24/7, " + phone + " 2026-12-26",
		"+44 20 7946 0958 24 hours":                                phone + " 24 hours",
		"+44 20 7946 0958 1-800-555-0199":                          phone + " " + phone,
		"+34 612 345 678 415-555-0132":                             phone + " " + phone,
		"+34 612 345 678/(415) 555-0132":                           phone + "/" + phone,
		"+34 612 345 678 555-123-4567":                             phone + " " + phone,
		"+34 612 345 678 +49 151 23456789":                         phone + " " + phone,
		"+34 612 345 678 12345678 parts":                           phone + " 12345678 parts",
		"+1 4155 550132 and +14155550132":                          phone + " and " + phone,
		"pay ES91 2100 0418 4502 0005 1332 now":                    "pay " + iban + " now",
		"NO93 8601 1117 947":                                       iban,
		"DE89-3704-0044-0532-0130-00, GB82 WEST 1234 5698 7654 32": iban + ", " + iban,
		"BE68 5390 0754 7034 IS THE ONE":                           iban + " IS THE ONE",
		"DE89 3704 0044 0532 0130 00.":                             iban + ".",
		"AB12 DE89 3704 0044 0532 0130 00 AB12 3456":               "AB12 " + iban + " AB12 3456",
		"XY34 AB12 NO93 8601 1117 947 GB82 WEST 1234 5698 7654 32": "XY34 AB12 " + iban + " " + iban,
		"_DE89 3704 0044 0532 0130 00":                             "_DE89 3704 0044 0532 0130 00",
		"MT84 MALT 0110 0001 2345 MTLC AST0 01S":                   iban, // 31 characters
		"DE89 3704 0044 0532-0130 00 now":                          iban + " now",
		"NO9386011117947":                                          iban,
	} {
		if got := redacted(t, g, text); got != want {
			t.Errorf("%q: %q, want %q", text, got, want)
		}
	}
	for _, text := range []string{
		"sales rose by +34 612 345 euros", "2026-12-26T01:02:03+01:00", "+0200 612 345 678", "1.5e+4915123456789", "v1.2.3+20261226120000",
		"a+34612345678", "+34 612 345 678a", "+1761580000", "+ 34 612 345 678", "+4915123456789012345", "612 34 56 78",
		"ES91 2100 0418 4502 0005 1332a", "+250 000 000", "+250000000", "+100000000", "+34 612 000 000", "+4915 000 000", "+234 567 890 123", "+999 612 345 678",
		"Opening  +4 813 174.31 / Closing  +58 570 587.02", "Change: +2 345 678.90 CAD, +46 812 345.60", "+2 345 678,90 and +2,345,678.90",
		"Serial QT10-9535-9543-9905-2718, sensor drift +3.97499496 -3.69551513", "MSFT  +2.83  696.57  540.53  5774983", "NVDA +12.40 1033.20 1020.80 40221900", "+250  4500  33000", "+48.8584123 2.2944813", "+49 1234567.89", "+468123456 or +468 123 456", "+34.612345 and +122.4194155", "+46.86008365,+7.44744742", "lat +48.858370123 lon +2.294481234", "+44.2079460958",
		"+2026-12-26 10:20:31 backup finished", "+2026-12-24 09:15;Muller;120", "+2026-12-24 1.4.2 smaller fixes", "+2026/12/26 1020", "+2026.12.26 1020", "+1985-12-26 100 items",
		"+34612345678xyz and +44 20 7946 0958xl", "+34 612...345 678", "DE89 370 4004 4053 2013 000", "DE52 1234 5678",
		"+123 456 789", "+234 567 890", "+234567890", "+234.567.890", "| +412 345 678 | +512 345 678 |",
		"ES91 2100 0418 4502 0005 1333", "AB12 CDEF GHIJ KLMN OPQR", "SKU: XX00 1234 5678 9012 3456",
	} {
		if got := redacted(t, g, text); got != text {
			t.Errorf("%q: %q, want no change", text, got)
		}
	}
	if found := spacedIBANs("ES02 2100 0418 0044 0023"); len(found) != 1 || found[0][1] != 24 { // the longer one, though "ES02 2100 0418 0044" is one too
		t.Errorf("of two IBANs with one beginning: %v", found)
	}
	if found := spacedIBANs("ES91 NO93 8601 1117 947"); len(found) != 1 { // its end is one too
		t.Errorf("one IBAN was found %d times", len(found))
	}
	// A number is one thing found, whatever parts of it look like.
	if found := g.detect(context.Background(), "+44 207 946 0958"); len(found) != 1 {
		t.Errorf("one number was found %d times: %+v", len(found), found)
	}
}

func redacted(t *testing.T, g *PIIGuardrail, text string) string {
	t.Helper()
	found := g.detect(context.Background(), text)
	if len(found) == 0 {
		return text
	}
	return replaceRanges(text, remediated(mergeDetections(text, found)))
}

func remediated(found []Detection) []Detection {
	for i, d := range found {
		found[i].Value = remediate(d.Value, d.EntityType, RemediationRedact)
	}
	return found
}

// Whatever a phone number stands beside, no digit is left out that is found without the
// numbers of other countries.
func TestNoNumberOfTheUSIsLost(t *testing.T) {
	random := rand.New(rand.NewPCG(1, 2))
	pieces := []string{"+44 20 7946 0958", "+34 612 345 678", "+4915123456789", "+49 30 1234567", "415-555-0132", "(415) 555-0132", "1-800-555-0199", "+1 415 555 0132", "+14155550132",
		"800.555.0199", "+298 123 456", "12", "2026-12-26", "+", "+1", "ES91 2100 0418 4502 0005 1332", "7", "555 0132"}
	joins := []string{" ", "/", " (", ") ", ", ", "-", "  ", ".", " - ", "", "\n", "x"}
	pattern := New(nil)
	find := func(text string) [][]int {
		for _, d := range pattern.detectors {
			if d.entityType == "phone" {
				return validPhoneMatches(text, d.pattern.FindAllStringIndex(text, -1))
			}
		}
		t.Fatal("no pattern for phone numbers")
		return nil
	}
	for range 50_000 {
		var b strings.Builder
		for range 2 + random.IntN(4) {
			b.WriteString(pieces[random.IntN(len(pieces))])
			b.WriteString(joins[random.IntN(len(joins))])
		}
		text := b.String()
		before := find(text)
		found := withInternationalPhones(text, slices.Clone(before))
		for i, m := range found {
			if i > 0 && m[0] < found[i-1][1] {
				t.Fatalf("%q: %v and %v overlap", text, found[i-1], m)
			}
		}
		for _, m := range before {
			if !slices.ContainsFunc(found, func(f []int) bool { return f[0] <= m[0] && m[1] <= f[1] }) {
				t.Fatalf("%q: %q was found and is not any more: %v", text, text[m[0]:m[1]], found)
			}
		}
	}
}

// Only phone numbers and IBANs are looked for when the check asks for them.
func TestNumbersOfOtherCountriesNeedTheirType(t *testing.T) {
	g := New(map[string]interface{}{"entities": []interface{}{"email"}, "international_formats": true})
	req := &models.ChatCompletionRequest{Messages: []models.Message{{Role: "user", Content: []byte(`"+34 612 345 678, ES91 2100 0418 4502 0005 1332"`)}}}
	if got := g.Check(context.Background(), &guardrails.CheckInput{Request: req}); !got.Pass {
		t.Errorf("%s", got.Message)
	}
}

// The time grows with the text and no faster. The race detector makes each step many times
// slower, so there a tenth of the text has the same limit.
func TestManyNumbersTakeNoLongerEach(t *testing.T) {
	part := 1
	if raceEnabled {
		part = 10
	}
	g := New(map[string]interface{}{"entities": []interface{}{"phone", "iban"}, "international_formats": true})
	for name, text := range map[string]string{
		"numbers": strings.Repeat("+34 612 345 678 555-123-4567 ", 200_000), "plus signs": strings.Repeat("+", 1<<20), "digits": "+" + strings.Repeat("1 ", 1<<19),
		"changes": strings.Repeat("+1 ", 1<<20), "amounts": strings.Repeat("+234 567 890 ", 80_000), "groups": strings.Repeat("AB12 ", 1<<18),
		"almost IBANs": strings.Repeat("ES91 2100 0418 4502 0005 1333 ", 40_000),
	} {
		text = text[:len(text)/part]
		start := time.Now()
		g.detect(context.Background(), text)
		if took := time.Since(start); took > 10*time.Second {
			t.Errorf("%s: %v for %d bytes", name, took, len(text))
		}
	}
}

// A rule without the key finds what it found before there was one, so an update refuses no
// request that passed. The value has to be true: a rule with another one is not taken.
func TestARuleWithoutTheKeyFindsWhatItFound(t *testing.T) {
	const texts = "+34 612 345 678, +44 (0)20 7946 0958, ES91 2100 0418 4502 0005 1332, (415) 555-0132, ES9121000418450200051332"
	const before, now = "+34 612 345 678, +44 (0)20 7946 0958, ES91 2100 0418 4502 0005 1332, [REDACTED:phone], [REDACTED:iban]",
		"[REDACTED:phone], [REDACTED:phone], [REDACTED:iban], [REDACTED:phone], [REDACTED:iban]"
	for name, tc := range map[string]struct {
		value any
		want  string
		wrong bool
	}{"no key": {nil, before, false}, "false": {false, before, false}, "true": {true, now, false}, "a text": {"true", before, true}, "a number": {1.0, before, true}} {
		cfg := map[string]interface{}{"entities": []interface{}{"phone", "iban"}, "remediation": "redact"}
		if tc.value != nil {
			cfg["international_formats"] = tc.value
		}
		g := New(cfg)
		req := &models.ChatCompletionRequest{Messages: []models.Message{{Role: "user", Content: []byte(`"` + texts + `"`)}}}
		g.Check(context.Background(), &guardrails.CheckInput{Request: req})
		if got := string(req.Messages[0].Content); got != `"`+tc.want+`"` {
			t.Errorf("%s: %s, want %s", name, got, tc.want)
		}
		if err := g.ValidateConfig(); (err != nil) != tc.wrong {
			t.Errorf("%s: %v", name, err)
		}
	}
}
