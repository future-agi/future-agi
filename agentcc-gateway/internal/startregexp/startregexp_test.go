package startregexp

import "testing"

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
		{"upper and lower case further inside", `(?:(?i)sk-)[a-z]+`, []string{"sk-"}, false},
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
