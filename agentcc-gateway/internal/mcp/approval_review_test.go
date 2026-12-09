package mcp

import (
	"strings"
	"testing"
)

// The review verdict sizes lines as the console's fields_view does: a leaf's
// JSON path plus its displayed JSON literal, escapes included, at most 2 KiB
// a line and 16 KiB in all; a value the console would not show as sent is not
// approvable.
func TestApprovalReviewSizesLinesAsTheConsoleShowsThem(t *testing.T) {
	for _, tc := range []struct {
		name, args, want string
	}{
		{"empty object", `{}`, reviewApprovable},
		{"line at the cap", `{"a":"` + strings.Repeat("x", 2045) + `"}`, reviewApprovable},
		{"line one byte over", `{"a":"` + strings.Repeat("x", 2046) + `"}`, reviewTooLarge},
		{"quotes escaped", `{"a":"` + strings.Repeat(`\"`, 1023) + `"}`, reviewTooLarge},
		{"zero-width escaped", `{"a":"` + strings.Repeat("\u200b", 340) + `"}`, reviewApprovable},
		{"zero-width escaped over", `{"a":"` + strings.Repeat("\u200b", 341) + `"}`, reviewTooLarge},
		{"bracketed key", `{"a.b":"` + strings.Repeat("x", 2039) + `"}`, reviewApprovable},
		{"bracketed key over", `{"a.b":"` + strings.Repeat("x", 2040) + `"}`, reviewTooLarge},
		{"integer", `{"n":12345678901234567890}`, reviewApprovable},
		{"decimal", `{"n":1.5}`, reviewApprovable},
		{"whole decimal", `{"n":100.0}`, reviewApprovable},
		// A number is bound as the console reads it back when that is the
		// same value (1e2 as 100.0, 1.50 as 1.5, -0 as 0, 1e-5 as 1e-05),
		// and the console shows that spelling, so it is approvable; one the
		// console reads as another value keeps its own spelling and is not.
		{"exponent", `{"n":1e2}`, reviewApprovable},
		{"trailing zero", `{"n":1.50}`, reviewApprovable},
		{"negative zero", `{"n":-0}`, reviewApprovable},
		{"small exponent", `{"n":1e-5}`, reviewApprovable},
		{"small exponent as bound", `{"n":2.5e-07}`, reviewApprovable},
		{"integer from an exponent", `{"n":1e16}`, reviewApprovable},
		{"more digits than a float keeps", `{"n":0.10000000000000000001}`, reviewNotShown},
		{"beyond a float", `{"n":1e400}`, reviewNotShown},
		{"below a float", `{"n":1e-400}`, reviewNotShown},
		{"nul", `{"s":"a\u0000b"}`, reviewNotShown},
		{"total over", `{` + reviewMany(17) + `}`, reviewTooLarge},
		{"total under", `{` + reviewMany(16) + `}`, reviewApprovable},
		// The console's unicodedata is Unicode 14.0: a character assigned
		// only later (U+31350, CJK Ext H, Unicode 15.0) is unassigned there
		// and shown as its 12-byte escape, whatever Go's tables say.
		{"newer letter escaped", `{"a":"` + strings.Repeat("\U00031350", 170) + `"}`, reviewApprovable},
		{"newer letter escaped over", `{"a":"` + strings.Repeat("\U00031350", 171) + `"}`, reviewTooLarge},
		{"newer letter in a key", `{"` + strings.Repeat("\U00031350", 100) + `":"` + strings.Repeat("x", 900) + `"}`, reviewTooLarge},
		{"newer emoji escaped over", `{"a":"` + strings.Repeat("\U0001FAE8", 171) + `"}`, reviewTooLarge},
	} {
		t.Run(tc.name, func(t *testing.T) {
			canonical, err := CanonicalApprovalBytes([]byte(tc.args))
			if err != nil {
				t.Fatal(err)
			}
			if got := reviewFields(canonical); got != tc.want {
				t.Fatalf("verdict = %s, want %s", got, tc.want)
			}
		})
	}
}

// TestApprovalReviewOfANumberIsTheConsolesVerdict: for every shared number
// case (api_contracts/gateway/mcp-approval-number-cases.json, which the
// console's tests read too), the review of the arguments the approval binds
// is approvable exactly when the console finds the stored call approvable,
// and not shown otherwise, as the console's approve_refusal says.
func TestApprovalReviewOfANumberIsTheConsolesVerdict(t *testing.T) {
	for _, c := range loadNumberCases(t).Cases {
		t.Run(c.Name, func(t *testing.T) {
			canonical, err := CanonicalApprovalBytes([]byte(c.Arguments))
			if err != nil {
				t.Fatal(err)
			}
			want := reviewNotShown
			if c.Approvable {
				want = reviewApprovable
			}
			if got := reviewFields(canonical); got != want {
				t.Fatalf("verdict for %s (bound as %s) = %s, want %s", c.Arguments, canonical, got, want)
			}
		})
	}
}

func reviewMany(n int) string {
	parts := make([]string, n)
	for i := range parts {
		parts[i] = `"k` + string(rune('a'+i)) + `":"` + strings.Repeat("y", 1000) + `"`
	}
	return strings.Join(parts, ",")
}
