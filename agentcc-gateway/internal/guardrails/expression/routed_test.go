package expression

import (
	"context"
	"encoding/json"
	"fmt"
	"math/rand/v2"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A rule that names the routed model refuses it. One that lists the models that it allows
// lets it pass and says that it is not listed.
func TestCheckRoutedTellsARuleThatNamesTheModelFromAListOfAllowedOnes(t *testing.T) {
	const passes, unlisted, refused = "passes", "passes, not listed", "refused"
	many := make([]string, 200)
	for i := range many {
		many[i] = fmt.Sprintf(`request.model == "other-%d"`, i)
	}
	for _, tc := range []struct{ rule, want string }{
		{`request.model == "fast"`, refused}, // the asked name
		{`request.model == "maker/secret-1"`, refused},
		{`request.model == "secret-1"`, refused}, // without the provider in front
		{`request.model in ["other", "secret-1"]`, refused},
		{`request.model matches "^secret-"`, refused},
		{`request.model contains "secret"`, refused},
		{`upper(request.model) startsWith "SECRET"`, refused},
		{`!(request.model != "secret-1")`, refused},
		{`request.model == "other"`, passes},
		{`request.stream == true`, passes},
		{`len(request.messages) > 9`, passes},
		{`request.model != "fast"`, unlisted},
		{`!(request.model in ["fast", "slow"])`, unlisted},
		{`!(request.model == "fast" || request.model == "slow")`, unlisted},
		{`request.model != "fast" && request.model != "slow"`, unlisted},
		{`!(request.model matches "^fa")`, unlisted},
		{`!(request.model matches "^(fa|sec)")`, passes},
		{`request.model != "fast" && request.model != "secret-1"`, passes},
		{`request.model != "fast" && len(request.messages) > 9`, passes},
		{`request.model == "secret-1" && len(request.messages) > 9`, passes},
		{`request.model == "secret-1" && len(request.messages) > 0`, refused},
		// An allow list and a deny list in one rule.
		{`!(request.model matches "^fa") || request.model matches "^secret-"`, refused},
		{`request.model matches "^secret-" || !(request.model matches "^fa")`, refused},
		{`!(request.model matches "^fa" && !(request.model contains "cret"))`, refused},
		{`!(request.model matches "^fa") || request.model matches "^hidden-"`, unlisted},
		{`!(request.model matches "^fa") || ` + strings.Join(many, " || "), unlisted},
		{`!(request.model matches "^fa") || ` + strings.Join(many, " || ") + ` || request.model == "secret-1"`, refused},
	} {
		check := New("models", map[string]interface{}{"expression": tc.rule, "message": "not this one"})
		if check.parsed == nil {
			t.Fatalf("%s: cannot be read", tc.rule)
		}
		input := &guardrails.CheckInput{Request: &models.ChatCompletionRequest{Model: "fast", Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hello"`)}}}}
		alone := check.Check(context.Background(), input)
		got := check.CheckRouted(context.Background(), input, []string{"maker/secret-1", "secret-1"})
		found := map[bool]string{true: passes, false: refused}[got.Pass]
		if got.Unlisted {
			found += ", not listed"
		}
		if found != tc.want || got.Pass == (got.Message != "") {
			t.Errorf("%.90s: %s, want %s (%+v)", tc.rule, found, tc.want, got)
		}
		if !alone.Pass && got.Pass {
			t.Errorf("%s: refuses the asked name, and passes with the routed one", tc.rule)
		}
		if input.Request.Model != "fast" {
			t.Fatalf("%s: the request that all checks read has another model now", tc.rule)
		}
		if none := check.CheckRouted(context.Background(), input, nil); none.Pass != alone.Pass || none.Unlisted {
			t.Errorf("%s: without a routed model it decides otherwise: %+v", tc.rule, none)
		}
	}
	if got := New("models", map[string]interface{}{"expression": `request.model ==`}).CheckRouted(context.Background(), nil, []string{"x"}); !got.Pass || got.Unlisted {
		t.Errorf("without a request: %+v", got)
	}
}

// A rule is true exactly when one of its cases is, also when it has too many of them.
func TestTheCasesOfARuleTogetherAreTheRule(t *testing.T) {
	random := rand.New(rand.NewPCG(1, 2))
	parts := []string{`request.model == "a"`, `request.model != "b"`, `request.model in ["a", "c"]`, `request.stream`, `request.user == "u"`, `len(request.model)`}
	var rule func(depth int) string
	rule = func(depth int) string {
		if depth == 0 || random.IntN(5) == 0 {
			return parts[random.IntN(len(parts))]
		}
		switch random.IntN(5) {
		case 0, 1:
			return "(" + rule(depth-1) + " && " + rule(depth-1) + ")"
		case 2, 3:
			return "(" + rule(depth-1) + " || " + rule(depth-1) + ")"
		}
		return "!(" + rule(depth-1) + ")"
	}
	single := 0
	for range 3000 {
		text := rule(1 + random.IntN(6))
		parsed, err := parse(text)
		if err != nil {
			t.Fatal(err)
		}
		cases := modelCases(parsed)
		if cases == nil {
			if strings.Contains(text, "request.model") {
				t.Fatalf("no cases for %s", text)
			}
			continue
		}
		if len(cases) == 1 && len(cases[0]) == 1 && cases[0][0].part == parsed {
			single++
		}
		for _, model := range []string{"a", "b", "c", ""} {
			for _, other := range []bool{true, false} {
				e := env{"request": map[string]interface{}{"model": model, "stream": other, "user": map[bool]string{true: "u"}[!other]}}
				some := false
				for _, conditions := range cases {
					all := true
					for _, c := range conditions {
						all = all && triggers(c.part, e) != c.not
					}
					some = some || all
				}
				if some != triggers(parsed, e) {
					t.Fatalf("%s with %v: the cases say %v", text, e, some)
				}
			}
		}
	}
	if single == 0 {
		t.Error("no rule was read as a single case")
	}
}
