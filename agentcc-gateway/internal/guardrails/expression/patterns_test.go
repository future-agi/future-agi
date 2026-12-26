package expression

import (
	"context"
	"fmt"
	"math/rand/v2"
	"regexp"
	"regexp/syntax"
	"runtime"
	"strings"
	"testing"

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

func forgetPatterns() {
	patterns.mu.Lock()
	defer patterns.mu.Unlock()
	patterns.compiled.Clear()
	patterns.room = 0
}

// letters is a class of so many letters that do not follow each other, and no two classes
// from one next have a letter together.
func letters(next *rune, ranges int) string {
	var class strings.Builder
	for range ranges {
		class.WriteRune(*next)
		*next += 2
	}
	return "[" + class.String() + "]"
}

// A pattern is compiled once, and what is kept of all rules has a limit.
func TestPatternsAreCompiledOnce(t *testing.T) {
	defer forgetPatterns()
	if compilePattern("^once-") != compilePattern("^once-") {
		t.Error("compiled twice")
	}
	if compilePattern("^(once") != nil || compilePattern("^(once") != nil {
		t.Error("a pattern that cannot be compiled")
	}
	for _, dear := range []string{`^\pL{990}$`, "^" + strings.Repeat("b", maxPatternText) + "$"} {
		if compilePattern(dear) == compilePattern(dear) {
			t.Errorf("%.20s: a dear pattern is kept", dear)
		}
	}
	for i := range 6000 {
		compilePattern(fmt.Sprintf("^name-%d$", i))
		if patterns.room > maxPatternRoom {
			t.Fatalf("%d is kept", patterns.room)
		}
	}
	if re := compilePattern("^once-"); re == nil || !re.MatchString("once-more") {
		t.Error("a pattern that was dropped is not compiled again")
	}
}

// What is kept takes no more memory than its limit, whatever the patterns are, and nothing
// of the rules that they came from.
func TestTheMemoryOfThePatternsHasALimit(t *testing.T) {
	brackets := func(n int, inner string) string {
		return "^" + strings.Repeat("(", n) + inner + strings.Repeat(")", n)
	}
	for _, tc := range []struct {
		name  string
		count int
		form  string
		kept  bool // at least one of them
	}{
		{"letters of all languages, repeated", 200, `^\pL{990}x%dy$`, false},
		{"letters of all languages, up to 64", 200, `^\pL{1,64}x%dy$`, false},
		{"brackets round a large class", 400, brackets(180, `\pL`) + `x%dy$`, false},
		{"brackets round a small class", 2000, brackets(12, `\p{Greek}`) + `x%dy$`, true},
		{"choices between classes", 400, `^(?:\p{Greek}a|\p{Cyrillic}b|\p{Arabic}c|\p{Latin}d|\p{Han}e|\p{Hebrew}f|\p{Thai}g|\p{Hangul}h)x%dy$`, false},
		{"choices between small classes", 2000, `^(?:\p{Thai}a|\p{Hebrew}b|\p{Hangul}c)x%dy$`, true},
		{"letters that can be left out", 2000, `^z?y?w?v?u?t?s?r?q?p?o?n?m?x%dy$`, true},
		{"plain names", 6864, `^vendor/model-%d$`, true},
		{"plain names, small and capital letters", 6864, `(?i)^vendor/model-%d$`, true},
	} {
		forgetPatterns()
		before, most, kept := heapInUse(), int64(0), false
		for i := range tc.count {
			pattern := fmt.Sprintf(tc.form, i)
			if compilePattern(pattern) == nil {
				t.Fatalf("cannot be compiled: %s", pattern)
			}
			if i%(tc.count/20) == 0 {
				most = max(most, heapInUse()-before)
			}
			if _, ok := patterns.compiled.Load(pattern); ok {
				kept = true
			}
		}
		t.Logf("%s: at most %d bytes for %d patterns", tc.name, most, tc.count)
		if most > maxPatternRoom || kept != tc.kept {
			t.Errorf("%s: %d bytes for %d patterns, kept %v; want at most %d, and %v", tc.name, most, tc.count, kept, maxPatternRoom, tc.kept)
		}
	}
	forgetPatterns()
	before := heapInUse()
	for i := range 20 {
		rule := fmt.Sprintf(`request.model matches "^small-%d$" || request.user == "%s"`, i, strings.Repeat("x", 1<<20))
		New("models", map[string]interface{}{"expression": rule}).Check(context.Background(), &guardrails.CheckInput{Request: &models.ChatCompletionRequest{Model: "fast"}})
	}
	if kept := heapInUse() - before; kept > 1<<20 {
		t.Errorf("%d bytes are kept of 20 rules that are gone", kept)
	}
	forgetPatterns()
}

// The room of a pattern is counted from its text alone. It is never less than what the
// compiled one takes.
func TestTheRoomOfAPatternIsNotCountedTooSmall(t *testing.T) {
	random := rand.New(rand.NewPCG(5, 6))
	next := rune(0x3400)
	var pattern func(depth int) string
	pattern = func(depth int) string {
		if depth == 0 {
			switch random.IntN(6) {
			case 0, 1:
				return letters(&next, 1+random.IntN(40))
			case 2:
				return []string{`\pL`, `\d`, `.`, `(?s:.)`, `\b`, `(?i:kS)`, `[^a]`}[random.IntN(7)]
			}
			next += 2
			return string(next)
		}
		switch random.IntN(6) {
		case 0:
			return "(" + pattern(depth-1) + ")"
		case 1:
			return "(?:" + pattern(depth-1) + "|" + pattern(depth-1) + "|" + pattern(depth-1) + ")"
		case 2:
			return "(?:" + pattern(depth-1) + ")" + []string{"?", "*", "+", "{3}", "{2,}", "{0,4}", "{2,5}", "{0}"}[random.IntN(8)]
		}
		return pattern(depth-1) + pattern(depth-1)
	}
	kept, counted := make([]*regexp.Regexp, 0, 50), int64(0)
	before := heapInUse()
	for turn := range 4000 {
		if next > 0x9000 {
			next = 0x3400
		}
		text := pattern(1 + random.IntN(5))
		if random.IntN(4) != 0 {
			text = "^" + text + "$"
		}
		if len(text) > maxPatternText {
			continue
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
		kept, counted = append(kept, regexp.MustCompile(text)), counted+patternRoom(text)
		if turn%50 == 49 {
			if took := heapInUse() - before; took > counted {
				t.Fatalf("50 patterns take %d bytes and are counted as %d", took, counted)
			}
			clear(kept)
			kept, counted, before = kept[:0], 0, heapInUse()
		}
	}
	runtime.KeepAlive(kept)
}

// In one check a pattern is compiled once for all names, also when it is too large to keep
// it: a routed call takes hardly more than one that is not.
func TestADearPatternIsCompiledOnceInACheck(t *testing.T) {
	forms := make([]string, 10)
	for i := range forms {
		forms[i] = fmt.Sprintf(`request.model matches "^\pL{400}%d$"`, i)
	}
	work := func(route ...string) float64 {
		input := &guardrails.CheckInput{Request: &models.ChatCompletionRequest{Model: "fast"}, Route: guardrails.Route{Names: route}}
		return testing.AllocsPerRun(3, func() {
			if got := New("models", map[string]interface{}{"expression": strings.Join(forms, " || ")}).Check(context.Background(), input); !got.Pass {
				t.Fatal("refused")
			}
		})
	}
	alone, routed := work(), work("one/first", "first")
	if alone < 1000 || routed > 1.2*alone {
		t.Errorf("%v allocations with a route and %v without", routed, alone)
	}
}
