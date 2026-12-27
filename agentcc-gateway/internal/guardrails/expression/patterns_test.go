package expression

import (
	"context"
	"fmt"
	"math/rand/v2"
	"regexp"
	"regexp/syntax"
	"runtime"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func heapInUse() int64 {
	runtime.GC()
	runtime.GC()
	var m runtime.MemStats
	runtime.ReadMemStats(&m)
	return int64(m.HeapAlloc)
}

// roomGoesTo waits until the rules that are gone have given their room back.
func roomGoesTo(t *testing.T, room int64) {
	t.Helper()
	for end := time.Now().Add(time.Minute); roomOfPatterns.Load() != room; time.Sleep(time.Millisecond) {
		if runtime.GC(); time.Now().After(end) {
			t.Fatalf("%d bytes are counted, want %d", roomOfPatterns.Load(), room)
		}
	}
}

// oneOf is a rule that refuses a model whose name has one of these forms.
func oneOf(forms ...string) *ExpressionGuardrail {
	return New("models", map[string]interface{}{"expression": `request.model matches "` + strings.Join(forms, `" || request.model matches "`) + `"`})
}

func asked(model string, route ...string) *guardrails.CheckInput {
	return &guardrails.CheckInput{Request: &models.ChatCompletionRequest{Model: model}, Route: guardrails.Route{Names: route}}
}

// keptOf counts the patterns that a rule of oneOf keeps.
func keptOf(rule *ExpressionGuardrail) (kept int) {
	count := func(n node) {
		if n.(*binaryNode).pattern.kept.Load() != nil {
			kept++
		}
	}
	if chain, ok := rule.parsed.(*chainNode); ok {
		for _, n := range chain.parts {
			count(n)
		}
	} else {
		count(rule.parsed)
	}
	return kept
}

// Only plain patterns are kept: the memory of any other one, and the time to read it, does
// not go by its text.
func TestOnlyPlainPatternsAreKept(t *testing.T) {
	many := strings.Repeat
	for pattern, want := range map[string]bool{
		`^gpt-4o(-mini)?$`:      true,
		`(?i)^vendor/model-\d+`: true,
		`^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,6}$`: true,
		`\bAKIA[0-9A-Z]{16}\b`:                              true,
		`(?i)password\s*[:=]\s*\S+`:                         true,
		`\b(?:\d[ -]*?){13,16}\b`:                           true,
		`\A\W\D\B.\t\z`:                                     true,
		`(?P<vendor>[^/]+)/(?s:.*)`:                         true,
		`[]a]|[^]a]|[a-]|[\]\-\w\s\n]|[[a]|\/|\_`:           true,
		`(?:a{5}){10}`:                                      true,
		`^a{50}$`:                                           true,
		`[` + letters(32) + `]`:                             true,
		many("b", maxPatternLen/2):                          true,
		many(`[`+letters(31)+`-]`, 11):                      true, // 374 characters
		`(?:\d[ -]*?){40}`:                                  true,

		`(?:a{3}){17}`:                         false, // 51 times
		`a{51}`:                                false,
		`a{2,51}`:                              false,
		`a{51,}`:                               false,
		`[` + letters(33) + `]`:                false,
		`[]` + letters(33) + `]`:               false,
		`\pL`:                                  false,
		`\PL`:                                  false,
		`[\pL]`:                                false,
		`[a\PC]`:                               false,
		`\p{Greek}`:                            false,
		`[^\d]`:                                false,
		`[^\w]`:                                false,
		`[^a\s]`:                               false,
		`[\D]`:                                 false,
		`[\W]`:                                 false,
		`[\S]`:                                 false,
		`[[:alpha:]]`:                          false,
		`[[:^alpha:]]`:                         false,
		`é`:                                    false,
		`[a-é]`:                                false,
		`\x{10ffff}`:                           false,
		`[a-\x{10ffff}]`:                       false,
		`[a-\177]`:                             false,
		`\Q\pL\E`:                              false,
		many("b", maxPatternLen+1):             false,
		many(`[`+letters(31)+`-]`, 12):         false, // 408 characters
		`^(?:\d[ -]*?){40}`:                    false, // small in its text, and large when it is tied to an end
		`^(?:` + many("ab|cd|ef|", 40) + `c)$`: false,
	} {
		rule := oneOf(pattern)
		if _, err := regexp.Compile(pattern); err != nil {
			t.Fatal(err)
		}
		if keptOf(rule) != 0 {
			t.Errorf("%.40s: compiled before a check", pattern)
		}
		for range 2 {
			rule.Check(context.Background(), asked("fast"))
		}
		if got := keptOf(rule) == 1; got != want {
			t.Errorf("%.40s: kept %v, want %v", pattern, got, want)
		}
	}
	broken := oneOf(`^(once`)
	if !broken.Check(context.Background(), asked("(once")).Pass || keptOf(broken) != 0 {
		t.Error("a pattern that cannot be compiled holds for a name")
	}
}

// letters are so many that do not follow each other.
func letters(count int) string {
	const all = "acegikmoqsuwyACEGIKMOQSUWY0246813579!#%"
	return all[:count]
}

// A kept pattern is compiled once, by whoever asks first, and answers as one that is not.
func TestAKeptPatternIsCompiledOnce(t *testing.T) {
	rule := oneOf(`^gpt-\d$`)
	n := rule.parsed.(*binaryNode)
	var all sync.WaitGroup
	for i := range 32 {
		all.Go(func() {
			model := []string{"gpt-4", "gpt-x"}[i%2]
			if got := rule.Check(context.Background(), asked(model)); got.Pass != (i%2 == 1) {
				t.Errorf("%s: passed %v", model, got.Pass)
			}
		})
	}
	all.Wait()
	if n.pattern.kept.Load() == nil || n.compiled(`^gpt-\d$`) != n.compiled(`^gpt-\d$`) {
		t.Error("compiled again")
	}
}

// A pattern that comes with the call is read from each call.
func TestAPatternOfTheCallIsNotKept(t *testing.T) {
	rule := New("models", map[string]interface{}{"expression": `request.model matches request.user`})
	for _, user := range []string{"^fast$", "^slow$", "^fast$"} {
		input := asked("fast", "one/first")
		input.Request.User = user
		if got := rule.Check(context.Background(), input); got.Pass != (user == "^slow$") {
			t.Errorf("%s: passed %v", user, got.Pass)
		}
	}
}

// The shapes of patterns whose memory was once counted too small, and others that are large
// when they are compiled, small in their text, or both.
func shapes() map[string]func(i int) string {
	fill := func(unit string, length int) string { return strings.Repeat(unit, length/len(unit)) }
	numbered := func(form string) func(i int) string {
		return func(i int) string { return strings.Replace(form, "#", fmt.Sprintf("%03d", i), 1) }
	}
	forms := map[string]string{
		"letters 990 times, both ends":            `^\pL{990}#$`,
		"letters 20 times, both ends":             `^\pL{20}#$`,
		"letters 5 times":                         `\pL{5}#`,
		"class of one table":                      `[` + fill(`\pL`, 380) + `]#`,
		"class of a table and its opposite":       `[` + fill(`\pL\PL`, 380) + `]#`,
		"class of an opposite":                    `[` + fill(`\PC`, 380) + `]#`,
		"class of the others and their opposite":  `[` + fill(`\pC\PC`, 380) + `]#`,
		"opposite of a class of a table":          `[^` + fill(`\pL`, 370) + `]#`,
		"class of a table, small and capital":     `(?i)[` + fill(`\pL`, 370) + `]#`,
		"range to a far letter":                   `(?i)[` + fill("B-\U0001e943", 360) + `]#`,
		"five classes":                            fill(`[`+fill(`\pL\PL`, 72)+`]`, 370) + `#`,
		"a short class of a table and opposite":   `[` + fill(`\pL\PL`, 30) + `]#`,
		"class of words, digits and spaces":       `[` + fill(`\w\d\s`, 380) + `]#`,
		"plain name":                              `^gpt-#-mini$`,
		"390 letters":                             fill(`x`, 390) + `#`,
		"380 letters, small and capital":          `(?i)` + fill(`k`, 380) + `#`,
		"380 letters, both ends":                  `(?i)^` + fill(`k`, 380) + `#$`,
		"brackets round a table":                  `^` + fill(`(`, 180) + `\pL` + fill(`)`, 180) + `#$`,
		"choices, both ends":                      `^(?:` + fill(`ab|cd|ef|`, 370) + `x)#$`,
		"letters that can be left out, both ends": `^a?b?c?d?e?f?g?h?i?j?k?l?m?n?o?p?q?r?s?t?u?v?w?x?y?z?#$`,
		"tables that can be left out":             `^(?:\pL-){0,12}#$`,
		"star of tables":                          `^(?:\pL+-)*#$`,
		"any sign 900 times":                      `^.{900}#$`,
		"empty brackets":                          fill(`()`, 380) + `#`,
		"named brackets":                          `(?P<abcdefghijklmnopqrst>a)(?P<bbcdefghijklmnopqrst>b)#`,
		"ends of words":                           fill(`\b`, 360) + `#`,
		"choice of tables":                        `(?:` + fill(`\pL|\pN|`, 320) + `x)#`,
		"scripts":                                 `^[\p{Greek}\p{Han}\p{Latin}\p{Arabic}]{8}#$`,
		"star in star":                            `(?:(?:a*)*b*)*#`,
		"mail address":                            `[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,6}#`,
		"class of single numbers":                 `[` + fill(`\x{1}\x{3}\x{5}`, 380) + `]#`,
		"class of a table, 20 times":              `[` + fill(`\pL\PL`, 120) + `]#`,
		"brackets round letters":                  `^` + fill(`(`, 30) + `a` + fill(`)`, 30) + `#$`,
		"class of 32, 16 times, both ends":        `(?i)^[` + letters(32) + `]{16}#$`,
		"choices that begin alike":                `^(?:vendor-a|vendor-b|vendor-c|vendor/d)-#$`,
	}
	all := make(map[string]func(i int) string, len(forms))
	for name, form := range forms {
		all[name] = numbered(form)
	}
	return all
}

// What is kept takes no more memory than what is counted for it, whatever the pattern is.
func TestWhatIsKeptIsCounted(t *testing.T) {
	const count = 40
	for name, shape := range shapes() {
		forms := make([]string, count)
		for i := range forms {
			forms[i] = shape(i)
		}
		if len(forms[0]) > maxPatternLen {
			t.Fatalf("%s: a text of %d", name, len(forms[0]))
		}
		dear := patternRoom(forms[0]) > maxPattern
		if dear {
			forms = forms[:2] // each is compiled again, and some take long
		}
		rule := oneOf(forms...)
		rule.Check(context.Background(), asked("fast")) // so that the rule itself is not counted
		for _, n := range rule.parsed.(*chainNode).parts {
			n.(*binaryNode).pattern = new(pattern)
		}
		roomGoesTo(t, 0)
		before := heapInUse()
		if !rule.Check(context.Background(), asked("fast")).Pass {
			t.Fatalf("%s: refused", name)
		}
		took, counted, kept := heapInUse()-before, roomOfPatterns.Load(), keptOf(rule)
		switch {
		case dear && (kept != 0 || counted != 0):
			t.Errorf("%s: %d are kept, counted as %d", name, kept, counted)
		case !dear && kept != count:
			t.Errorf("%s: %d of %d are kept", name, kept, count)
		case !dear && took > counted:
			t.Errorf("%s: %d kept patterns take %d bytes and are counted as %d", name, kept, took, counted)
		}
		runtime.KeepAlive(rule)
	}
}

// What is kept of all rules has a limit. Above it a rule works as before, and what it had
// kept goes with it.
func TestTheMemoryOfThePatternsHasALimit(t *testing.T) {
	rules := make([]*ExpressionGuardrail, 80)
	for r := range rules {
		forms := make([]string, 100)
		for i := range forms {
			forms[i] = fmt.Sprintf(`^vendor/model-%d-%d$`, r, i)
		}
		rules[r] = oneOf(forms...)
	}
	roomGoesTo(t, 0)
	before, kept := heapInUse(), 0
	for r := range rules {
		if !rules[r].Check(context.Background(), asked("fast")).Pass {
			t.Fatal("refused")
		}
		if model := fmt.Sprintf("vendor/model-%d-%d", r, 99); rules[r].Check(context.Background(), asked(model)).Pass {
			t.Fatalf("%s passed", model)
		}
		kept += keptOf(rules[r])
		if room := roomOfPatterns.Load(); room > maxPatterns {
			t.Fatalf("%d bytes are counted", room)
		}
	}
	if kept == 0 || kept == 8000 {
		t.Fatalf("%d of 8,000 patterns are kept", kept)
	}
	if room := roomOfPatterns.Load(); room < maxPatterns-maxPattern {
		t.Errorf("%d bytes are counted, so there was room for more", room)
	}
	if took := heapInUse() - before; took < maxPatterns/10 || took > maxPatterns {
		t.Errorf("%d kept patterns take %d bytes", kept, took)
	}
	if last := rules[len(rules)-1]; keptOf(last) != 0 {
		t.Error("the last rule keeps patterns, and there was no room")
	}
	last := rules[len(rules)-1]
	clear(rules)
	roomGoesTo(t, 0)
	if last.Check(context.Background(), asked("fast")); keptOf(last) != 100 {
		t.Errorf("%d of 100 patterns are kept when the other rules are gone", keptOf(last))
	}
	runtime.KeepAlive(last)
}

// The room of a plain pattern is counted from its text alone. It is never less than what
// the compiled one takes.
func TestTheRoomOfAPatternIsNotCountedTooSmall(t *testing.T) {
	random := rand.New(rand.NewPCG(5, 6))
	const signs = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_/:"
	class := func() string {
		text := []string{"[", "[", "[^"}[random.IntN(3)]
		for range 1 + random.IntN(30) {
			at := random.IntN(len(signs))
			text += signs[at : at+1]
			if random.IntN(8) == 0 {
				text += "-" + string(max('z', signs[at]))
			}
		}
		return text + "]"
	}
	var form func(depth int) string
	form = func(depth int) string {
		if depth == 0 {
			switch random.IntN(6) {
			case 0, 1:
				return class()
			case 2:
				return []string{`\w`, `\d`, `.`, `(?s:.)`, `\b`, `(?i:kS)`, `[^a]`, `\W`, `[\s\w\d]`}[random.IntN(9)]
			}
			return signs[random.IntN(20):][:1+random.IntN(12)]
		}
		switch random.IntN(6) {
		case 0:
			return "(" + form(depth-1) + ")"
		case 1:
			return "(?:" + form(depth-1) + "|" + form(depth-1) + "|" + form(depth-1) + ")"
		case 2:
			return "(?:" + form(depth-1) + ")" + []string{"?", "*", "+", "{3}", "{2,}", "{0,4}", "{2,5}", "{0}"}[random.IntN(8)]
		}
		return form(depth-1) + form(depth-1)
	}
	kept, counted, small := make([]*regexp.Regexp, 0, 50), int64(0), 0
	before := heapInUse()
	for range 6000 {
		text := form(1 + random.IntN(5))
		if random.IntN(4) != 0 {
			text = "^" + text + "$"
		}
		if random.IntN(4) == 0 {
			text = "(?i)" + text
		}
		if len(text) > maxPatternLen {
			continue
		}
		if !plain(text) {
			t.Fatalf("%q is not plain", text)
		}
		re, err := syntax.Parse(text, syntax.Perl)
		if err != nil {
			t.Fatal(err)
		}
		size := patternSize{jumps: 2}
		size.add(re, 1)
		prog, err := syntax.Compile(re.Simplify())
		if err != nil {
			t.Fatal(err)
		}
		reads, characters := int64(0), int64(0)
		for _, inst := range prog.Inst {
			switch inst.Op {
			case syntax.InstRune, syntax.InstRune1:
				reads++
				characters += int64(len(inst.Rune))
			case syntax.InstRuneAny, syntax.InstRuneAnyNotNL:
				reads++
			}
		}
		if jumps := int64(len(prog.Inst)) - reads; size.reads < reads || size.jumps < jumps || size.characters < characters {
			t.Fatalf("%q is counted as %+v, and has %d %d %d", text, size, reads, jumps, characters)
		}
		// The memory itself, of fifty at a time.
		if room := patternRoom(text); room <= maxPattern {
			kept, counted, small = append(kept, regexp.MustCompile(text)), counted+room, small+1
		}
		if len(kept) == 50 {
			if took := heapInUse() - before; took > counted {
				t.Fatalf("50 patterns take %d bytes and are counted as %d", took, counted)
			}
			clear(kept)
			kept, counted, before = kept[:0], 0, heapInUse()
		}
	}
	if small < 1000 {
		t.Errorf("only %d patterns were small enough to be kept", small)
	}
	runtime.KeepAlive(kept)
}

// In one check a pattern is read once for all names, also when it is not kept: a check
// makes no more of it than regexp does, however many names a model has.
func TestADearPatternIsCompiledOnceInACheck(t *testing.T) {
	if raceEnabled {
		t.Skip("the race detector lets regexp make its own store anew for each match")
	}
	names := make([]string, 50)
	for i := range names {
		names[i] = fmt.Sprintf("one/first-%d", i)
	}
	bytes := func(do func()) int64 {
		do()
		var before, after runtime.MemStats
		runtime.ReadMemStats(&before)
		do()
		runtime.ReadMemStats(&after)
		return int64(after.TotalAlloc - before.TotalAlloc)
	}
	for form, count := range map[string]int{
		`^[` + strings.Repeat(`\pL`, 100) + `]%d$`:         10,
		`^(?:` + strings.Repeat("ab|cd|ef|", 40) + `c)%d$`: 100,
	} {
		forms := make([]string, count)
		for i := range forms {
			forms[i] = fmt.Sprintf(form, i)
		}
		alone := bytes(func() {
			for _, form := range forms {
				regexp.MustCompile(form)
			}
		})
		for _, route := range [][]string{nil, names[:1], names[:5], names} {
			rule := oneOf(forms...)
			if took := bytes(func() {
				if got := rule.Check(context.Background(), asked("fast", route...)); !got.Pass {
					t.Fatal("refused")
				}
			}); alone < 1<<20 || took > alone+alone/10 {
				t.Errorf("%.20s, %d names: a check takes %d bytes, and to compile its patterns once takes %d", form, len(route), took, alone)
			}
		}
	}
}

// A rule about the whole request reads it for one name after the other, and holds it once.
func TestALargeRequestIsHeldOnce(t *testing.T) {
	names := make([]string, 50)
	for i := range names {
		names[i] = fmt.Sprintf("one/first-%d", i)
	}
	const size = 4 << 20
	input := asked("fast", names...)
	input.Request.User = strings.Repeat("x", size)
	rule := New("text", map[string]interface{}{"expression": `lower(request) contains "secret"`})
	var most int64
	done := make(chan struct{})
	go func() {
		defer close(done)
		if !rule.Check(context.Background(), input).Pass {
			t.Error("refused")
		}
	}()
	before := heapInUse()
	for running := true; running; {
		select {
		case <-done:
			running = false
		default:
			most = max(most, heapInUse()-before)
		}
	}
	if most > 16*size {
		t.Errorf("at most %d MB for a request of %d MB", most>>20, size>>20)
	}
}
