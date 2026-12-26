package expression

import (
	"context"
	"encoding/json"
	"fmt"
	"math"
	"math/rand/v2"
	"reflect"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// A rule that names the routed model refuses it. One that lists the models that it allows
// lets it pass and says that it is not listed.
func TestARuleThatNamesTheRoutedModelIsToldFromAListOfAllowedOnes(t *testing.T) {
	const passes, unlisted, refused = "passes", "passes, not listed", "refused"
	many := make([]string, 1500)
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
		// About the length or the form of a name, and not about this model.
		{`len(request.model) > 4`, unlisted},
		{`len(request.model) > 4 && request.model != "fast"`, unlisted},
		{`len(request.model) > 13`, passes},
		{`request.model matches "^[^F].+$" && request.model != "fast"`, unlisted},
		{`request.model matches "^.{5,}$"`, unlisted},
		{`(request.model contains "s" && !(request.model in ["fast", "slow"])) || (!(request.model contains "s") && request.model != "plain")`, unlisted},
		{`request.model matches "^[a-z0-9.-]+$" && request.model != "fast"`, passes}, // the provider's name in front is not of this form
		{`request.model matches "[0-9]"`, unlisted},
		{`request.model contains "/"`, passes}, // without the provider in front it is not of this form
		{`request.model > "g"`, unlisted},
		{`len(request.model) > 6 && len(request.model) < 15`, unlisted},
		{`len(request.model) == 8`, passes},
	} {
		check := New("models", map[string]interface{}{"expression": tc.rule, "message": "not this one"})
		if check.parsed == nil {
			t.Fatalf("%s: cannot be read", tc.rule)
		}
		input := &guardrails.CheckInput{Request: &models.ChatCompletionRequest{Model: "fast", Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hello"`)}}}}
		alone := check.Check(context.Background(), input)
		input.Route = guardrails.Route{Names: []string{"maker/secret-1", "secret-1"}, Another: true}
		got := check.Check(context.Background(), input)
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
		input.Route.Another = false
		if same := check.Check(context.Background(), input); same.Pass != got.Pass || same.Unlisted {
			t.Errorf("%s: another name of the same model is said to be not listed: %+v", tc.rule, same)
		}
	}
	if got := New("models", map[string]interface{}{"expression": `request.model == "x"`}).Check(context.Background(), &guardrails.CheckInput{Route: guardrails.Route{Names: []string{"x"}, Another: true}}); !got.Pass || got.Unlisted {
		t.Errorf("without a request: %+v", got)
	}
}

// condition is a part of a rule without && and || of its own, or the opposite of one.
type condition struct {
	part node
	not  bool
}

// casesOf writes out the cases of a small rule: each way in which it is true (or not, with
// not), with all its conditions together.
func casesOf(n node, not bool) [][]condition {
	switch v := n.(type) {
	case *unaryNode:
		return casesOf(v.operand, !not)
	case *chainNode:
		all := casesOf(v.parts[0], not)
		for _, item := range v.parts[1:] {
			next := casesOf(item, not)
			if (v.op == "||") != not {
				all = append(all, next...)
				continue
			}
			var both [][]condition
			for _, l := range all {
				for _, r := range next {
					both = append(both, slices.Concat(l, r))
				}
			}
			all = both
		}
		return all
	}
	return [][]condition{{{part: n, not: not}}}
}

// A rule names the routed model exactly when one of its cases holds for that and for none
// of the unlisted names. The one walk over the rule finds what its cases, all written out,
// say.
func TestTheWalkOverARuleSaysWhatItsCasesSay(t *testing.T) {
	random := rand.New(rand.NewPCG(1, 2))
	conditions := []string{`request.model == "a"`, `request.model != "b"`, `request.model in ["a", "c"]`, `request.stream`, `request.user == "u"`, `len(request.model) > 1`,
		`request.model matches "^[a-z]"`, `request.model contains "z"`, `request.model == request.user`, `request.model contains "/"`, `!(request.model < "c")`, `!!(request.model == "c")`,
		`(request.model matches "^[a-c]$") == request.stream`, `request.user in [request.model, "a"]`, `"a-c" matches request.model`}
	var rule func(depth int) string
	rule = func(depth int) string {
		if depth == 0 || random.IntN(6) == 0 {
			return conditions[random.IntN(len(conditions))]
		}
		switch random.IntN(5) {
		case 0, 1:
			return "(" + rule(depth-1) + " && " + rule(depth-1) + ")"
		case 2, 3:
			return "(" + rule(depth-1) + " || " + rule(depth-1) + ")"
		}
		return "!(" + rule(depth-1) + ")"
	}
	found := map[string]int{}
	for range 20000 {
		text := rule(1 + random.IntN(3))
		check := New("models", map[string]interface{}{"expression": text})
		if check.parsed == nil {
			t.Fatalf("cannot be read: %s", text)
		}
		if !check.split().readsModel {
			continue // it says the same for every name
		}
		cases := casesOf(check.parsed, false)
		routed := []string{"a", "b", "c", "cz", "m/a"}[random.IntN(5)]
		request := map[string]interface{}{"model": routed, "stream": random.IntN(2) == 0, "user": []string{"u", "a", "zx"}[random.IntN(3)]}
		holds := func(c []condition, name string) bool {
			request["model"] = name
			return !slices.ContainsFunc(c, func(c condition) bool { return triggers(c.part, env{"request": request}) == c.not })
		}
		want := "passes"
		for _, c := range cases {
			if !holds(c, routed) {
				continue
			}
			if want == "passes" {
				want = "not listed"
			}
			if !slices.ContainsFunc(unlistedNames[:], func(name string) bool { return holds(c, name) }) {
				want = "names it"
			}
		}
		asked := []string{"asked", "b", "zz/9"}[random.IntN(3)]
		if slices.ContainsFunc(cases, func(c []condition) bool { return holds(c, asked) }) {
			want = "names it" // refused by the asked name
		}
		request["model"] = asked
		got := check.checkRoute(context.Background(), env{"request": request}, request, guardrails.Route{Names: []string{routed}, Another: true})
		said := map[bool]string{true: "passes", false: "names it"}[got.Pass]
		if got.Unlisted {
			said = "not listed"
		}
		if said != want {
			t.Fatalf("%s with %v routed to %s: %s, its cases say %s", text, request, routed, said, want)
		}
		found[want]++
	}
	if len(found) != 3 || min(found["passes"], found["not listed"], found["names it"]) < 500 {
		t.Errorf("the rules are too much alike: %v", found)
	}
}

// What a rule says of the unlisted names is kept between requests only for conditions that
// read nothing but the model.
func TestARuleOnOtherFieldsIsAskedAnewForEachRequest(t *testing.T) {
	check := New("models", map[string]interface{}{"expression": `request.model == request.user`})
	for _, tc := range []struct {
		user string
		pass bool
	}{{unlistedNames[0], true}, {"first", false}, {"other", true}, {"first", false}} {
		got := check.Check(context.Background(), &guardrails.CheckInput{Request: &models.ChatCompletionRequest{Model: "fast", User: tc.user}, Route: guardrails.Route{Names: []string{"first"}, Another: true}})
		if got.Pass != tc.pass {
			t.Errorf("for %q: %+v", tc.user, got)
		}
	}
}

// longRule has ten pairs and very many conditions more, all of which hold together.
func longRule(conditions int) string {
	var rule strings.Builder
	for i := range 10 {
		fmt.Fprintf(&rule, `(request.model != "p%d" || request.model != "q%d") && `, i, i)
	}
	for i := range conditions {
		fmt.Fprintf(&rule, `request.model != "x-%d" && `, i)
	}
	return rule.String() + `request.model != "fast"`
}

// A long rule is split and asked about a routed name in a short time, and with the reading
// of its text it takes not much more.
func TestALongRuleIsReadAndAskedQuickly(t *testing.T) {
	rule := longRule(20000)
	if len(rule) < 550_000 {
		t.Fatalf("the rule has %d characters", len(rule))
	}
	limit, limitOfAll := 100*time.Millisecond, 2*time.Second
	if raceEnabled {
		limit, limitOfAll = 20*limit, 20*limitOfAll
	}
	route := guardrails.Route{Names: []string{"one/first", "first"}, Another: true}
	var took, all time.Duration
	for range 20 { // a busy machine
		start := time.Now()
		check := New("models", map[string]interface{}{"expression": rule})
		if got := check.Check(context.Background(), &guardrails.CheckInput{Request: &models.ChatCompletionRequest{Model: "fast"}, Route: route}); !got.Pass || !got.Unlisted {
			t.Fatalf("%+v", got)
		}
		all = time.Since(start)
		check = New("models", map[string]interface{}{"expression": rule})
		request := map[string]interface{}{"model": "fast"}
		start = time.Now()
		if got := check.checkRoute(context.Background(), env{"request": request}, request, route); !got.Pass || !got.Unlisted {
			t.Fatalf("%+v", got)
		}
		if took = time.Since(start); took <= limit && all <= limitOfAll {
			return
		}
	}
	t.Errorf("%s for a rule of %d characters, %s with the reading; want at most %s and %s", took, len(rule), all, limit, limitOfAll)
}

// leaves is a caller that is gone when it is looked for the third time.
type leaves struct {
	context.Context
	looked int
}

func (l *leaves) Err() error {
	if l.looked++; l.looked >= 3 {
		return context.Canceled
	}
	return nil
}

func TestNobodyIsAskedForAfterTheCallerHasLeft(t *testing.T) {
	check := New("models", map[string]interface{}{"expression": longRule(20000)})
	caller := &leaves{Context: context.Background()}
	got := check.Check(caller, &guardrails.CheckInput{Request: &models.ChatCompletionRequest{Model: "fast"}, Route: guardrails.Route{Names: []string{"one/first", "first"}, Another: true}})
	if got.Err == nil || caller.looked != 4 { // the fourth time for the result's error
		t.Errorf("%+v after %d looks at the caller", got, caller.looked)
	}
}

// The same between two names, for a rule about the whole of a large request. What was asked
// until then is not taken for an answer, also not by the next check.
func TestNobodyIsAskedForAfterTheCallerHasLeftBetweenTwoNames(t *testing.T) {
	for _, rule := range []string{`request contains "secret"`, `len(request.model) > 3`} {
		check := New("models", map[string]interface{}{"expression": rule})
		input := &guardrails.CheckInput{Request: &models.ChatCompletionRequest{Model: "fa"}, Route: guardrails.Route{Names: []string{"one/first", "first"}}}
		caller := &leaves{Context: context.Background()}
		if got := check.Check(caller, input); got.Err == nil || caller.looked != 4 {
			t.Errorf("%s: %+v after %d looks at the caller", rule, got, caller.looked)
		}
		if got := check.Check(context.Background(), input); !got.Pass {
			t.Errorf("%s: refused by the next check", rule)
		}
	}
}

// A model can have more names than are asked about in one walk. Each of them counts, and the
// asked one is the same in each walk.
func TestEachOfManyNamesOfAModelCounts(t *testing.T) {
	for _, many := range []int{1, 2, namesAtOnce - 2, namesAtOnce - 1, namesAtOnce, namesAtOnce + 1, 3 * namesAtOnce} {
		names := make([]string, many)
		for i := range names {
			names[i] = fmt.Sprintf("one/first-%d", i)
		}
		for _, at := range []int{0, many / 2, many - 1} {
			for form, pass := range map[string]bool{
				`request.model == "%s"`:           false,
				`request.model matches "^%s$"`:    false,
				`request contains "%s"`:           false,
				`request.model != "%s"`:           true,
				`request.model in ["fast", "%s"]`: false,
				`request.model contains "/"`:      true,
				`!(request.model in ["fast", "%s"]) && !(request contains "none") && len(request.model) > 20`: true,
			} {
				asked := "fast"
				if !pass {
					asked = "slow"
				}
				rule := strings.Replace(form, "%s", names[at], 1)
				if form == `request.model != "%s"` {
					asked = names[at] // a list of the only name that is allowed
				}
				got := New("models", map[string]interface{}{"expression": rule}).Check(context.Background(), &guardrails.CheckInput{Request: &models.ChatCompletionRequest{Model: asked}, Route: guardrails.Route{Names: names}})
				if got.Pass != pass {
					t.Errorf("%d names, %s: passed %v", many, rule, got.Pass)
				}
			}
		}
	}
}

// Rules about the length or the form of a name, for a name that they hold for. None of them
// names it.
func TestARuleAboutTheFormOfANameNamesNoModel(t *testing.T) {
	for _, rule := range []string{
		`len(request.model) > 3 && len(request.model) < 9`,
		`len(request.model) == 5`,
		`request.model matches "^[a-z]{3,10}$"`,
		`request.model matches "^[a-z]+$" && len(request.model) > 2`,
		`!(request.model matches "[0-9]") && len(request.model) > 2 && !(request.model contains "/")`,
	} {
		got := New("models", map[string]interface{}{"expression": rule}).Check(context.Background(), &guardrails.CheckInput{Request: &models.ChatCompletionRequest{Model: "one/first"}, Route: guardrails.Route{Names: []string{"first"}}})
		if !got.Pass {
			t.Errorf("%s refuses", rule)
		}
	}
}

// A condition asked about several names at once says what it says of each of them.
func TestAConditionIsAskedAboutAllNamesAtOnce(t *testing.T) {
	random := rand.New(rand.NewPCG(3, 4))
	leaves := []string{`request.model`, `request.user`, `request.stream`, `request`, `request.none`, `request.model.none`, `"a"`, `"^[a-c]"`, `5`, `true`, `metadata.key`, `["a", "zx"]`}
	var value func(depth int) string
	value = func(depth int) string {
		if depth == 0 || random.IntN(4) == 0 {
			return leaves[random.IntN(len(leaves))]
		}
		switch random.IntN(5) {
		case 0:
			return []string{"len", "lower", "upper", "has", "unknown"}[random.IntN(5)] + "(" + value(depth-1) + ")"
		case 1:
			return "[" + value(depth-1) + ", " + value(depth-1) + "]"
		case 2:
			return "!(" + value(depth-1) + ")"
		}
		return "(" + value(depth-1) + " " + []string{"==", "!=", "<", ">=", "contains", "startsWith", "endsWith", "matches", "in", "&&", "||"}[random.IntN(11)] + " " + value(depth-1) + ")"
	}
	names := []interface{}{"a", "zx", "one/first", "", nil}
	differ := 0
	for range 20000 {
		text := value(4)
		parsed, err := parse(text)
		if err != nil {
			t.Fatal(err)
		}
		request := map[string]interface{}{"model": "asked", "user": "a", "stream": true}
		q := question{env: env{"request": request, "metadata": map[string]interface{}{"key": "zx"}}, request: request}
		at := q.evalEach(parsed)
		if at.each != nil {
			differ++
		}
		for _, name := range names {
			alone := map[string]interface{}{"model": name, "user": "a", "stream": true}
			want := eval(parsed, env{"request": alone, "metadata": q.env["metadata"]})
			if got := at.of(name); !reflect.DeepEqual(got, want) {
				t.Fatalf("%s for %v is %#v, alone %#v", text, name, got, want)
			}
		}
	}
	if differ < 5000 {
		t.Errorf("only %d conditions were about the model", differ)
	}
}

// The short ways of a comparison say what the long one says: text that is a number is
// compared as one, and the second part of && and || counts only where the first leaves it
// open.
func TestTheShortWaysOfAComparisonSayTheSame(t *testing.T) {
	texts := []string{"", "a", "5", "5.0", "05", "+5", "-5", ".5", "5e0", "0x5p0", "inf", "Infinity", "-Inf", "nan", "NaN", "in", "no", "5a", "a5", "true", "gpt-5", " 5", "5 ", "_5", "1_0", "\u0665"}
	values := []interface{}{nil, true, false, 5.0, 0.5, 100000000000.0, map[string]interface{}{"a": 1.0}, []interface{}{"5"}}
	for _, text := range texts {
		values = append(values, text)
		got, ok := toFloat(text)
		want, err := strconv.ParseFloat(text, 64)
		if ok != (err == nil) || ok && got != want && !(math.IsNaN(got) && math.IsNaN(want)) {
			t.Errorf("%q as a number is %v %v, want %v %v", text, got, ok, want, err)
		}
	}
	for _, value := range values {
		e := env{"request": map[string]interface{}{"x": value}}
		for _, text := range texts {
			for op, want := range map[string]bool{"==": compare(value, text) == 0, "!=": compare(value, text) != 0} {
				rule, err := parse(fmt.Sprintf(`request.x %s "%s"`, op, text))
				if err != nil {
					t.Fatal(err)
				}
				if got := triggers(rule, e); got != want {
					t.Errorf("%v %s %q is %v, want %v", value, op, text, got, want)
				}
			}
			rule, err := parse(fmt.Sprintf(`request.x in ["other", "%s"]`, text))
			if err != nil {
				t.Fatal(err)
			}
			if got, want := triggers(rule, e), compare(value, text) == 0 || compare(value, "other") == 0; got != want {
				t.Errorf("%v in a list with %q is %v, want %v", value, text, got, want)
			}
		}
	}
	for _, left := range []string{"true", "false", `"a"`, `""`, "0", "[1]", "request.none"} {
		for _, right := range []string{"true", "false", `"a"`, `""`, "0", "[1]", "request.none"} {
			holds := func(text string) bool {
				rule, err := parse(text)
				if err != nil {
					t.Fatal(err)
				}
				return triggers(rule, env{"request": map[string]interface{}{}})
			}
			if holds(left+" && "+right) != (holds(left) && holds(right)) || holds(left+" || "+right) != (holds(left) || holds(right)) {
				t.Errorf("%s and %s", left, right)
			}
		}
	}
}

// 50 policies of a key, each with 100 names, for a call that is routed to another model.
func BenchmarkFiftyRulesOfAHundredNames(b *testing.B) {
	names := func(form, between string) string {
		all := make([]string, 100)
		for i := range all {
			all[i] = fmt.Sprintf(form, i)
		}
		return strings.Join(all, between)
	}
	for name, rule := range map[string]string{
		"in":       `!(request.model in ["fast", ` + names(`"vendor/model-%d"`, ", ") + `])`,
		"and":      names(`request.model != "vendor/model-%d"`, " && ") + ` && request.model != "fast"`,
		"or":       names(`request.model == "vendor/model-%d"`, " || "),
		"patterns": names(`request.model matches "^vendor/model-%d-"`, " || "),
	} {
		var checks []*ExpressionGuardrail
		for range 50 {
			checks = append(checks, New("models", map[string]interface{}{"expression": rule}))
		}
		for route, names := range map[string][]string{"asked": nil, "routed": {"one/first", "first"}} {
			input := &guardrails.CheckInput{Request: &models.ChatCompletionRequest{Model: "fast", Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hello"`)}}}, Route: guardrails.Route{Names: names, Another: true}}
			b.Run(name+"/"+route, func(b *testing.B) {
				for b.Loop() {
					for _, check := range checks {
						if !check.Check(context.Background(), input).Pass {
							b.Fatal("refused")
						}
					}
				}
			})
		}
	}
}
