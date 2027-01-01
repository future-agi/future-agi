package guardrails

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"math/rand"
	"strings"
	"sync/atomic"
	"syscall"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// slowTextRemains is a search of its own for each run that was taken out: in
// body as written or JSON-escaped, and with decoded in the strings of body.
func slowTextRemains(body []byte, before, after []string, decoded bool) bool {
	texts := []string{string(body)}
	if decoded {
		_ = eachString(context.Background(), texts[0], true, func(s string) { texts = append(texts, strings.Join(strings.Fields(s), " ")) })
	}
	for k := range before {
		kept := map[string]bool{}
		for _, w := range strings.Fields(after[k]) {
			kept[w] = true
		}
		run := ""
		for _, w := range append(strings.Fields(before[k]), "") {
			if w != "" && !kept[w] {
				run = strings.TrimSpace(run + " " + w)
				continue
			}
			for i, text := range texts {
				if escaped, _ := json.Marshal(run); len(run) >= minPhrase && before[k] != after[k] &&
					(strings.Contains(text, run) || i == 0 && strings.Contains(text, string(escaped[1:len(escaped)-1]))) {
					return true
				}
			}
			run = ""
		}
	}
	return false
}

func TestRemovedTextRemainsAnswersAsASearchForEachRun(t *testing.T) {
	words := []string{"token", "tokens", "max_token", "aaaaa", "aaaaaaa", "aaaaaaaaaa", "ab", "x", "a@b.example", `"q"uote`, "<b>&", "ééé", "日本語", "\ufffdbad", "to\\ken", "[R]"}
	rng := rand.New(rand.NewSource(1))
	text := func() string {
		var b strings.Builder
		for range rng.Intn(9) {
			b.WriteString(words[rng.Intn(len(words))])
			b.WriteString([]string{" ", " ", "", "\n"}[rng.Intn(4)])
		}
		for range max(0, rng.Intn(5)-2) { // a tool's output is often JSON
			raw, _ := json.MarshalIndent(map[string]any{words[rng.Intn(len(words))]: b.String(), "l": []any{words[rng.Intn(len(words))], 12345}}, "", " ")
			b.Reset()
			b.Write(raw)
		}
		return b.String()
	}
	found := map[bool]int{}
	for range 30000 {
		var before, after []string
		for range 1 + rng.Intn(3) {
			was := text()
			is := was
			for range rng.Intn(3) {
				is = strings.ReplaceAll(is, words[rng.Intn(len(words))], "[R]")
			}
			before, after = append(before, was), append(after, is)
		}
		sent := after
		if rng.Intn(3) == 0 {
			sent = before // no rewrite was written
		}
		body, err := json.Marshal(map[string]any{"max_tokens": 1, "input": sent, "other": text()})
		if err != nil {
			t.Fatal(err)
		}
		want := slowTextRemains(body, before, after, true)
		if !want && slowTextRemains(body, before, after, false) {
			t.Fatalf("the strings of the body do not hold what the body does: %s", body)
		}
		got, err := removedTextRemains(context.Background(), body, before, after)
		if err != nil || got != want {
			t.Fatalf("got %v, %v, want %v\nbody %s\nbefore %q\nafter %q", got, err, want, body, before, after)
		}
		found[want]++
	}
	if found[true] < 1000 || found[false] < 1000 {
		t.Fatalf("answers %v, want many of both", found)
	}
}

// wordsRemain is remainingWord for one check that made after of before.
func wordsRemain(ctx context.Context, original, sent []byte, before, after []string) (bool, error) {
	words, err := removedWords(ctx, before, after)
	if err != nil {
		return false, err
	}
	taken := map[string]wireRewriter{}
	for word, n := range words {
		if n > 0 {
			taken[word] = wireRewriter{}
		}
	}
	word, err := remainingWord(ctx, original, sent, before, after, taken)
	return word != "", err
}

// Above 16 runs they are looked for in an index.
func TestRemovedTextRemainsWithManyRuns(t *testing.T) {
	var before, after, one []string
	for i := range 17 {
		value := fmt.Sprintf("user%d@example.com", i)
		before, after = append(before, "mail "+value), append(after, "mail [R]")
		one = append(one, "mail [R]")
		if i == 11 {
			one[i] = before[i]
		}
	}
	for _, tc := range []struct {
		name string
		sent []string
		want bool
	}{{"one left", one, true}, {"none left", after, false}} {
		body, err := json.Marshal(map[string]any{"input": tc.sent})
		if err != nil {
			t.Fatal(err)
		}
		if got, err := removedTextRemains(context.Background(), body, before, after); got != tc.want || err != nil {
			t.Errorf("%s: got %v, %v, want %v", tc.name, got, err, tc.want)
		}
	}
}

func TestRemovedWordsRemain(t *testing.T) {
	for _, tc := range []struct {
		name, original, sent, before, after string
		want                                bool
	}{
		{name: "taken out", original: `{"max_tokens":9,"t":"my token"}`, sent: `{"max_tokens":9,"t":"my [R]"}`, before: "my token", after: "my [R]"},
		{name: "not taken out", original: `{"t":"my token"}`, sent: `{"t":"my token"}`, before: "my token", after: "my [R]", want: true},
		{name: "also where no check reads", original: `{"t":"my token","user":"token"}`, sent: `{"t":"my [R]","user":"token"}`, before: "my token", after: "my [R]"},
		{name: "in one of two places", original: `{"t":["my token","my token"]}`, sent: `{"t":["my [R]","my token"]}`, before: "my token my token", after: "my [R] my [R]", want: true},
		{name: "escaped by the client", original: `{"t":"M\u00fcller R\u0026D a\/b"}`, sent: `{"t":"M\u00fcller R\u0026D a\/b"}`, before: "Müller R&D a/b", after: "[R] R&D a/b", want: true},
		{name: "escaped by the client, written unescaped", original: `{"t":"M\u00fcllers und M\u00fcller"}`, sent: `{"t":"Müllers und [R]"}`, before: "Müllers und Müller", after: "Müllers und [R]"},
		{name: "a line break between", original: `{"t":"falcon\ncondor"}`, sent: `{"t":"falcon\ncondor"}`, before: "falcon\ncondor", after: "[R]\n[R]", want: true},
		{name: "a short word", original: `{"t":"my ab"}`, sent: `{"t":"my ab"}`, before: "my ab", after: "my [R]", want: true},
		{name: "a word that the mask holds", original: `{"t":"block it"}`, sent: `{"t":"block it"}`, before: "block it", after: "[REDACTED:blocklist] it", want: true},
		{name: "a symbol", original: `{"t":"my 🦅"}`, sent: `{"t":"my 🦅"}`, before: "my 🦅", after: "my [R]", want: true},
		{name: "a symbol taken out", original: `{"t":"my 🦅"}`, sent: `{"t":"my [R]"}`, before: "my 🦅", after: "my [R]"},
		{name: "a number", original: `{"t":{"card":4111111111111111}}`, sent: `{"t":{"card":4111111111111111}}`, before: `{"card":4111111111111111}`, after: `{"card":"[R]"}`, want: true},
		{name: "arguments that are an object in the body", original: `{"in":{"k":"M\u00fc x"},"u":"u00fc M"}`, sent: `{"in":{"k":"[R] x"},"u":"u00fc M"}`, before: `{"k":"M\u00fc x"}`, after: `{"k":"[R] x"}`},
		{name: "arguments that are a string in the body", original: `{"in":"{\"k\":\"M\\u00fc x\"}"}`, sent: `{"in":"{\"k\":\"M\\u00fc x\"}"}`, before: `{"k":"M\u00fc x"}`, after: `{"k":"[R] x"}`, want: true},
		{name: "a body that is no JSON", original: `my token`, sent: `my token`, before: "my token", after: "my [R]", want: true},
		{name: "nothing taken out", original: `{"t":"my token"}`, sent: `{"t":"my token"}`, before: "my token", after: "my token"},
	} {
		got, err := wordsRemain(context.Background(), []byte(tc.original), []byte(tc.sent), []string{tc.before}, []string{tc.after})
		if got != tc.want || err != nil {
			t.Errorf("%s: got %v, %v, want %v", tc.name, got, err, tc.want)
		}
	}
}

// remainsCase is a request of about n bytes and what a check makes of it.
func remainsCase(kind string, n int) (original, sent []byte, before, after []string) {
	var was, is strings.Builder
	size := 0
	if kind == "one long value" { // that begins as the rest of the text does
		was.WriteString(strings.Repeat("a", n/3) + "@example.com ")
		is.WriteString("[REDACTED] ")
	}
	for i := 0; size < n; i++ {
		removed := "token"
		if strings.HasPrefix(kind, "different values") {
			removed = fmt.Sprintf("user%d@example.com", i)
		} else if kind == "one long value" {
			removed = strings.Repeat("a", 2*n/3)
		}
		fmt.Fprintf(&was, "%s x%d ", removed, i%7)
		if kind == "one long value" {
			fmt.Fprintf(&is, "%s x%d ", removed, i%7)
		} else {
			fmt.Fprintf(&is, "[REDACTED] x%d ", i%7)
		}
		size += len(removed) + 4
		if strings.HasSuffix(kind, "short messages") || size >= n {
			before, after = append(before, was.String()), append(after, is.String())
			was.Reset()
			is.Reset()
		}
	}
	body := func(texts []string) []byte {
		raw, _ := json.Marshal(map[string]any{"token": 5, "input": texts})
		return raw
	}
	return body(before), body(after), before, after
}

var remainsKinds = []string{"one word", "different values", "one word, short messages", "different values, short messages", "one long value"}

// The limit is far above what these need. It is processor time, so a busy
// machine does not count.
func TestRemainingTextIsLookedForInOnePass(t *testing.T) {
	ctx := context.Background()
	used := func() time.Duration {
		var use syscall.Rusage
		_ = syscall.Getrusage(syscall.RUSAGE_SELF, &use)
		return time.Duration(use.Utime.Nano())
	}
	for _, kind := range remainsKinds {
		original, sent, before, after := remainsCase(kind, 1<<20)
		start := used()
		if remains, err := wordsRemain(ctx, original, sent, before, after); remains || err != nil {
			t.Errorf("%s, words: got %v, %v", kind, remains, err)
		}
		if remains, err := removedTextRemains(ctx, sent, before, after); remains != strings.HasPrefix(kind, "one word") || err != nil {
			t.Errorf("%s, text: got %v, %v", kind, remains, err)
		}
		if took := used() - start; took > 30*time.Second {
			t.Errorf("%s: took %v of processor time", kind, took)
		}
	}
}

// ownRewriter always rewrites the request, as pii-detection with a remediation
// does.
type ownRewriter struct{ secretRedactor }

func (ownRewriter) RewritesRequest() bool { return true }

// longWire has a body that takes long to read.
type longWire struct{ kpWire }

func (w *longWire) Body() []byte { return []byte("[" + strings.Repeat("1,", 12<<20) + w.sent + "]") }

// The search for text that remains stops at the check's time limit, and that
// is a failure of the run that confirms the rewrite.
func TestKeyPolicyRedactWhoseSearchTakesTooLong(t *testing.T) {
	for _, tc := range []struct {
		name, action  string
		own, failOpen bool
		code, want    string
	}{
		{name: "redact", action: "redact", code: "guardrail_unavailable", want: "blocked"},
		{name: "redact, fail_open", action: "redact", failOpen: true, code: "guardrail_unavailable", want: "blocked"},
		{name: "remediation of its own", action: "log", own: true, failOpen: true, code: "remediation_unavailable", want: "blocked"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			policy := &tenant.KeyGuardrailPolicy{ID: "p", Name: "P", Mode: "enforce", KeyIDs: []string{"key-a"}, Checks: map[string]*tenant.GuardrailCheck{
				"secret-detection": {Enabled: true, Action: tc.action}}}
			var check Guardrail = secretRedactor{runs: &atomic.Int32{}}
			if tc.own {
				check = ownRewriter{secretRedactor{own: true, runs: &atomic.Int32{}}}
			}
			p := keyTestPlugin(&tenant.GuardrailConfig{FailOpen: &tc.failOpen, TimeoutMs: 400, KeyPolicies: []*tenant.KeyGuardrailPolicy{policy}},
				map[string]Guardrail{"secret-detection": check})
			wire := &longWire{}
			rc := kpWireContext("my secret", &wire.kpWire)
			rc.PassThrough = wire
			defer rc.Release()
			res := p.ProcessRequest(context.Background(), rc)
			if code := ""; res.Error != nil {
				code = res.Error.Code
				if code != tc.code {
					t.Fatalf("refused with %s, want %q", code, tc.code)
				}
			} else if tc.code != "" {
				t.Fatalf("sent, want %s", tc.code)
			}
			if len(rc.GuardrailResults) != 1 || rc.GuardrailResults[0].Outcome != tc.want {
				t.Fatalf("record %+v, want the outcome %q", rc.GuardrailResults, tc.want)
			}
			if tc.want == "redacted" && !strings.Contains(rc.GuardrailResults[0].Message, "confirm the rewrite failed") {
				t.Errorf("record %+v does not name the failed confirmation", rc.GuardrailResults)
			}
		})
	}
}

// slowRedactor is a secretRedactor that takes its time.
type slowRedactor struct {
	secretRedactor
	name  string
	takes time.Duration
}

func (g slowRedactor) Name() string { return g.name }
func (g slowRedactor) Check(ctx context.Context, in *CheckInput) *CheckResult {
	time.Sleep(g.takes)
	return g.secretRedactor.Check(ctx, in)
}

// The check that took the text out is not refused for the time that the one
// after it, which finds nothing left, takes.
func TestKeyPolicyRedactBeforeASlowCheck(t *testing.T) {
	t.Parallel()
	redact := &tenant.GuardrailCheck{Enabled: true, Action: "redact"}
	policy := &tenant.KeyGuardrailPolicy{ID: "p", Name: "P", Mode: "enforce", KeyIDs: []string{"key-a"},
		Checks: map[string]*tenant.GuardrailCheck{"a": redact, "b": redact}}
	p := keyTestPlugin(&tenant.GuardrailConfig{TimeoutMs: 1500, KeyPolicies: []*tenant.KeyGuardrailPolicy{policy}}, map[string]Guardrail{
		"a": slowRedactor{secretRedactor{runs: &atomic.Int32{}}, "a", 900 * time.Millisecond},
		"b": slowRedactor{secretRedactor{runs: &atomic.Int32{}}, "b", 900 * time.Millisecond}})
	wire := &kpWireBody{}
	rc := kpWireContext("my secret", &wire.kpWire)
	rc.PassThrough = wire
	defer rc.Release()
	if res := p.ProcessRequest(context.Background(), rc); res.Error != nil || wire.sent != `"my ***"` {
		t.Errorf("sent %s, error %+v, want the text redacted", wire.sent, res.Error)
	}
}

func TestTheSearchForRemainingTextStopsWithItsContext(t *testing.T) {
	original, sent, before, after := remainsCase("different values", 1<<10)
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if _, err := wordsRemain(ctx, original, sent, before, after); !errors.Is(err, context.Canceled) {
		t.Errorf("words: got %v, want the error of the context", err)
	}
	if _, err := removedTextRemains(ctx, sent, before, after); !errors.Is(err, context.Canceled) {
		t.Errorf("text: got %v, want the error of the context", err)
	}
	original, sent, before, after = remainsCase("different values, short messages", 1<<16)
	for name, search := range map[string]func(context.Context) error{
		"words": func(ctx context.Context) error {
			_, err := wordsRemain(ctx, original, sent, before, after)
			return err
		},
		"text": func(ctx context.Context) error {
			_, err := removedTextRemains(ctx, sent, before, after)
			return err
		},
	} {
		all := &endingContext{Context: context.Background(), after: 1 << 30}
		if err := search(all); err != nil || all.asked < 1000 {
			t.Fatalf("%s: got %v after %d looks at the context, want many and no error", name, err, all.asked)
		}
		half := &endingContext{Context: context.Background(), after: all.asked / 2}
		if err := search(half); !errors.Is(err, context.Canceled) || half.asked > half.after+10 {
			t.Errorf("%s: got %v after %d looks at a context that ended at %d", name, err, half.asked, half.after)
		}
	}
}

// endingContext ends after it was asked for its error so many times.
type endingContext struct {
	context.Context
	asked, after int
}

func (c *endingContext) Err() error {
	if c.asked++; c.asked > c.after {
		return context.Canceled
	}
	return nil
}
