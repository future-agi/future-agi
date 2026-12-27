package startregexp

import (
	"regexp"
	"testing"
)

// An expression that can match what none of its starts begins would leave a match unseen, so
// it does not compile.
func TestEveryMatchHasOneOfTheStarts(t *testing.T) {
	for _, tc := range []struct {
		name, expr string
		starts     []string
		ok         bool
	}{
		{"each alternative has its start", `sk-[a-z]+|AIza[a-z]+|(?:AKIA|ASIA)[0-9]{2}`, []string{"sk-", "AIza", "AKIA", "ASIA"}, true},
		{"an optional start", `(?i)(?:x-)?api[_-]?key`, []string{"x-api", "api"}, true},
		{"an alternative without its start", `sk-[a-z]+|ghp_[a-z]+`, []string{"sk-"}, false},
		{"an alternative with the first letter of another", `sk-[a-z]+|sq0[a-z]+`, []string{"sk-"}, false},
		{"an optional start that is not named", `(?:x-)?api`, []string{"x-api"}, false},
		{"a class", `[a-z]{40}`, []string{"a"}, false},
		{"any character", `.key`, []string{"key"}, false},
		{"nothing", `(?:sk-)*`, []string{"sk-"}, false},
		{"upper and lower case further inside", `(?:(?i)sk-)[a-z]+`, []string{"SK-"}, false},
		{"a start in upper case with (?i)", `(?i)sk-[a-z]+`, []string{"SK-"}, false},
		{"the start of the text", `^sk-[a-z]+`, []string{"sk-"}, false},
		{"a word boundary", `\bsk-[a-z]+`, []string{"sk-"}, false},
		{"a word boundary at the end", `sk-[a-z]+\b`, []string{"sk-"}, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			defer func() {
				if refused := recover() != nil; refused == tc.ok {
					t.Errorf("refused = %v, want %v", refused, !tc.ok)
				}
			}()
			MustCompile(Token, tc.starts, tc.expr)
		})
	}
}

// What a match has taken does not come before the next one: not a backslash that would make
// what follows an escape, and not a character that no token has.
func TestAMatchDoesNotStandBeforeTheNext(t *testing.T) {
	const expr = `a[\\ ]?`
	plain := regexp.MustCompile(`(^|[^A-Za-z0-9_]|\\(?:[bfnrt]|u[0-9A-Fa-f]{4}))` + expr)
	re := MustCompile(Token, []string{"a"}, expr)
	var try func(s string, pieces int)
	try = func(s string, pieces int) {
		if want, got := plain.ReplaceAllString(s, "${1}<>"), re.ReplaceAllString(s, "<>"); got != want {
			t.Fatalf("text %q\nwant %q\ngot  %q", s, want, got)
		}
		if pieces > 0 {
			for _, piece := range []string{"a", `\`, "n", "u0000", " "} {
				try(s+piece, pieces-1)
			}
		}
	}
	try("", 6)
}
