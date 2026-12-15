package mcp

import (
	"strings"
	"testing"
)

// Combining marks (nonspacing Mn and enclosing Me) are shown by the console
// as \uXXXX escapes, in keys and values alike, so the gateway sizes them as
// the escapes the console shows, not as their raw UTF-8 bytes.
func TestApprovalReviewSizesCombiningMarksAsTheirEscapes(t *testing.T) {
	for _, tc := range []struct {
		name, args, want string
	}{
		{"stroke at the cap", `{"a":"` + strings.Repeat("\u0338", 340) + `"}`, reviewApprovable},
		{"stroke over", `{"a":"` + strings.Repeat("\u0338", 341) + `"}`, reviewTooLarge},
		{"enclosing over", `{"a":"` + strings.Repeat("\u20dd", 341) + `"}`, reviewTooLarge},
		{"accent on a letter over", `{"a":"` + strings.Repeat("e\u0301", 300) + `"}`, reviewTooLarge},
		{"mark in a key over", `{"` + strings.Repeat("\u0338", 200) + `":"` + strings.Repeat("x", 900) + `"}`, reviewTooLarge},
		{"supplementary mark over", `{"a":"` + strings.Repeat("\U0001d167", 171) + `"}`, reviewTooLarge},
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
