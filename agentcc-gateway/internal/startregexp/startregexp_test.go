package startregexp

import (
	"reflect"
	"regexp"
	"strings"
	"testing"
)

// everyText calls f with all texts of up to n of pieces.
func everyText(pieces []string, n int, f func(s string)) {
	var grow func(s string, n int)
	grow = func(s string, n int) {
		f(s)
		if n > 0 {
			for _, piece := range pieces {
				grow(s+piece, n-1)
			}
		}
	}
	grow("", n)
}

func TestMatchesAreThoseOfThePlainExpression(t *testing.T) {
	for expr, pieces := range map[string][]string{
		`\bab?\b`:                       {"a", "b", " ", "_", "\u00e9", "\xc3"},
		`(?i)\bsk[a-c]+`:                {"s", "K", "\u017f", "\u212a", "b", "-"},
		`(?i)k{2}s|\bk\b`:               {"S", "k", "\u017f", "\u212a", " ", "\xe2"},
		`(?i)ks+|[^k]\b`:                {"\xe2\x84", "\xaa", "\xc5", "\xbf", "k", "S"}, // characters cut in two
		`[^a]b`:                         {"a", "b", "\u00e9", "\u4e2d", "\xc3", "\xa9"},
		`.b|\B\xa9|\x{FFFD}`:            {"b", "\n", "\u00e9", "\xc3", "\xa9", "\ufffd"},
		`^ab|b$|a(?:\bb|\B )`:           {"a", "b", " ", "\n"},
		`(?:ab|a)(?:b?|\d+)a`:           {"a", "b", "1", "-"},
		`(?:a?b|\ba{2})-?`:              {"a", "b", "-", " "},
		`(?:(?:\b|(?:))*)a|aaaaaaaaab?`: {"a", "aaa", "b", "-"},
		`(a)|(b)(-)?`:                   {"a", "b", "-", " "},
	} {
		plain, re := regexp.MustCompile(expr), MustCompile(expr)
		everyText(pieces, 6, func(s string) {
			want, got := plain.FindAllStringIndex(s, -1), re.FindAllStringIndex(s, -1)
			if len(want)+len(got) > 0 && !reflect.DeepEqual(got, want) {
				t.Fatalf("%s in %q: %v, want %v", expr, s, got, want)
			}
			if got := re.MatchString(s); got != (len(want) > 0) {
				t.Fatalf("%s in %q: MatchString is %v", expr, s, got)
			}
			if want, got := plain.ReplaceAllString(s, "<$1$0$2>"), re.ReplaceAllString(s, "<$1$0$2>"); got != want {
				t.Fatalf("%s in %q: replaced to %q, want %q", expr, s, got, want)
			}
		})
	}
}

// What a match has taken does not come before the next one: not a backslash that would make
// what follows an escape, and not a character that no token has.
func TestTokenHasItsStartBeforeIt(t *testing.T) {
	const before = `(^|[^A-Za-z0-9_]|\\(?:[bfnrt]|u[0-9A-Fa-f]{4}))`
	for _, expr := range []string{`a[\\ ]?`, `(?i)a[\\ ]?`} {
		plain := regexp.MustCompile(expr[:len(expr)-len(`a[\\ ]?`)] + before + `a[\\ ]?`)
		re := MustCompileToken(expr)
		everyText([]string{"a", `\`, "n", "R", "u0000", "U00e9", "\u017f", " "}, 5, func(s string) {
			if want, got := plain.ReplaceAllString(s, "${1}<>"), re.ReplaceAllString(s, "<>"); got != want {
				t.Fatalf("%s in %q: %q, want %q", expr, s, got, want)
			}
		})
	}
}

func TestExpressionWithoutATableIsRefused(t *testing.T) {
	many := make([]string, 26) // words that are different from their first letters on
	for i := range many {
		many[i] = strings.Repeat(string(rune('A'+i)), 2) + "0123456789"
	}
	for _, expr := range []string{`a*`, `\b`, `(?:ab)?`, `a|`, strings.Join(many, "|")} {
		func() {
			defer func() {
				if recover() == nil {
					t.Errorf("%s compiles", expr)
				}
			}()
			MustCompile(expr)
		}()
	}
}
