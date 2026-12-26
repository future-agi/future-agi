package pii

import (
	"context"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Each text, and what is left of it when phone numbers and IBANs are masked.
func TestNumbersOfOtherCountries(t *testing.T) {
	g := New(map[string]interface{}{"entities": []interface{}{"phone", "iban"}, "remediation": "redact"})
	const phone, iban = "[REDACTED:phone]", "[REDACTED:iban]"
	for text, want := range map[string]string{
		"phone +34 612 345 678 and (415) 555-0132": "phone " + phone + " and " + phone,
		"+34612345678":                                             phone,
		"tel:+4915123456789":                                       "tel:" + phone,
		"+49 151 23456789.":                                        phone + ".",
		"+44 20 7946 0958 or +44 (0)20 7946 0958":                  phone + " or " + phone,
		"+44 207 946 0958":                                         phone, // a part of it has the form of a US number
		"+47 22 12 34 56, +45 32-12-34-56":                         phone + ", " + phone,
		"+33.1.23.45.67.89":                                        phone,
		"+91\u00a098765\u00a043210":                                phone,
		"(+34) 612 345 678":                                        "(" + phone,
		"+298 123456":                                              phone, // nine digits
		"+352 261 234 or +252612345":                               phone + " or " + phone,
		"+298 123 456, +376312345, +597 421 234":                   phone + ", " + phone + ", " + phone,
		"+46 8 123 456":                                            phone,
		"+34 900 100 000":                                          phone,
		"+234 567 890 123":                                         phone, // twelve digits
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
		"ES91 2100 0418 4502 0005 1332a", "+250 000 000", "+250000000", "+100000000", "+34 612 000 000", "+4915 000 000", "+123 456 789", "+234 567 890", "+234567890", "+234.567.890", "| +412 345 678 | +512 345 678 |",
		"ES91 2100 0418 4502 0005 1333", "AB12 CDEF GHIJ KLMN OPQR", "SKU: XX00 1234 5678 9012 3456",
	} {
		if got := redacted(t, g, text); got != text {
			t.Errorf("%q: %q, want no change", text, got)
		}
	}
	if found := spacedIBANs("XX02 2100 0418 0091 0035"); len(found) != 1 || found[0][1] != 24 { // the longer one, though "XX02 2100 0418 0091" is one too
		t.Errorf("of two IBANs with one beginning: %v", found)
	}
	if found := spacedIBANs("XX02 NO93 8601 1117 947"); len(found) != 1 { // its end is one too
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

// Only phone numbers and IBANs are looked for when the check asks for them.
func TestNumbersOfOtherCountriesNeedTheirType(t *testing.T) {
	g := New(map[string]interface{}{"entities": []interface{}{"email"}})
	req := &models.ChatCompletionRequest{Messages: []models.Message{{Role: "user", Content: []byte(`"+34 612 345 678, ES91 2100 0418 4502 0005 1332"`)}}}
	if got := g.Check(context.Background(), &guardrails.CheckInput{Request: req}); !got.Pass {
		t.Errorf("%s", got.Message)
	}
}

// The time grows with the text and no faster.
func TestManyNumbersTakeNoLongerEach(t *testing.T) {
	g := New(map[string]interface{}{"entities": []interface{}{"phone", "iban"}})
	for name, text := range map[string]string{
		"numbers": strings.Repeat("+34 612 345 678 555-123-4567 ", 200_000), "plus signs": strings.Repeat("+", 1<<20), "digits": "+" + strings.Repeat("1 ", 1<<19),
		"changes": strings.Repeat("+1 ", 1<<20), "amounts": strings.Repeat("+234 567 890 ", 80_000), "groups": strings.Repeat("AB12 ", 1<<18),
		"almost IBANs": strings.Repeat("ES91 2100 0418 4502 0005 1333 ", 40_000),
	} {
		start := time.Now()
		g.detect(context.Background(), text)
		if took := time.Since(start); took > 10*time.Second {
			t.Errorf("%s: %v for %d bytes", name, took, len(text))
		}
	}
}
