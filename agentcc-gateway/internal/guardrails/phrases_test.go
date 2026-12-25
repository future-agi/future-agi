package guardrails

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"math/rand"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// slowTextRemains answers as removedTextRemains does, with a search of its own
// for each run.
func slowTextRemains(original, body []byte, before, after []string) bool {
	for k := range before {
		kept := map[string]bool{}
		for _, w := range strings.Fields(after[k]) {
			kept[w] = true
		}
		var runs []string
		run := ""
		for _, w := range append(strings.Fields(before[k]), "") {
			if w != "" && !kept[w] {
				run = strings.TrimSpace(run + " " + w)
				continue
			}
			runs, run = append(runs, run), ""
		}
		for _, run := range runs {
			if len(run) < 5 || before[k] == after[k] {
				continue
			}
			removed := 0
			for i := range before {
				removed += strings.Count(before[i], run) - strings.Count(after[i], run)
			}
			for _, form := range []string{run, jsonEscaped(run)} {
				left := bytes.Count(body, []byte(form))
				if left > 0 && (original == nil || bytes.Count(original, []byte(form))-left < removed) {
					return true
				}
			}
		}
	}
	return false
}

func TestRemovedTextRemainsAnswersAsASearchForEachRun(t *testing.T) {
	words := []string{"token", "tokens", "max_token", "aaaaa", "aaaaaaa", "aaaaaaaaaa", "ab", "x", "a@b.example", `"q"uote`, "<b>&", "ééé", "日本語", "\xffbad\xff", "to\\ken", "[R]"}
	rng := rand.New(rand.NewSource(1))
	text := func() string {
		var b strings.Builder
		for range rng.Intn(9) {
			b.WriteString(words[rng.Intn(len(words))])
			b.WriteString([]string{" ", " ", "", "\n"}[rng.Intn(4)])
		}
		return b.String()
	}
	found := map[bool]int{}
	for range 30000 {
		var before, after []string
		out := text()
		for range 1 + rng.Intn(3) {
			was := text()
			is := was
			for range rng.Intn(3) {
				is = strings.ReplaceAll(is, words[rng.Intn(len(words))], "[R]")
			}
			before, after = append(before, was), append(after, is)
		}
		body := func(texts []string) []byte {
			raw, err := json.Marshal(map[string]any{"max_tokens": 1, "input": texts, "other": out})
			if err != nil {
				t.Fatal(err)
			}
			return raw
		}
		original, sent := body(before), body(after)
		if rng.Intn(3) == 0 {
			sent = original // no rewrite was written
		}
		if rng.Intn(3) == 0 {
			original = nil
		}
		want := slowTextRemains(original, sent, before, after)
		got, err := removedTextRemains(context.Background(), original, sent, before, after)
		if err != nil || got != want {
			t.Fatalf("got %v, %v, want %v\noriginal %s\nsent %s\nbefore %q\nafter %q", got, err, want, original, sent, before, after)
		}
		found[want]++
	}
	if found[true] < 1000 || found[false] < 1000 {
		t.Fatalf("answers %v, want many of both", found)
	}
}

// remainsCase is a request of about n bytes and what a check makes of it.
func remainsCase(kind string, n int) (original, sent []byte, before, after []string) {
	field := "max_out"
	if strings.HasSuffix(kind, "a field of that name") {
		field = "max_tokens"
	}
	var was, is strings.Builder
	size := 0
	for i := 0; size < n; i++ {
		removed := "token"
		if strings.HasPrefix(kind, "different values") {
			removed = fmt.Sprintf("user%d@example.com", i)
		}
		fmt.Fprintf(&was, "%s x%d ", removed, i%7)
		fmt.Fprintf(&is, "[REDACTED] x%d ", i%7)
		size += len(removed) + 4
		if strings.HasSuffix(kind, "short messages") || size >= n {
			before, after = append(before, was.String()), append(after, is.String())
			was.Reset()
			is.Reset()
		}
	}
	body := func(texts []string) []byte {
		raw, _ := json.Marshal(map[string]any{"model": "m", field: 5, "input": texts})
		return raw
	}
	return body(before), body(after), before, after
}

var remainsKinds = []string{"one word", "one word and a field of that name", "different values", "one word, short messages", "different values, short messages"}

// One search for each run takes minutes for these.
func TestRemovedTextRemainsReadsLongTextsOnce(t *testing.T) {
	for _, kind := range remainsKinds {
		original, sent, before, after := remainsCase(kind, 1<<20)
		ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
		if remains, err := removedTextRemains(ctx, original, sent, before, after); remains || err != nil {
			t.Errorf("%s: got %v, %v", kind, remains, err)
		}
		cancel()
	}
}

// longRunRedactor takes out words of the letter a. The search for them in a
// text of many such words, each a part of the next, is slow.
type longRunRedactor struct{ secretRedactor }

func (g longRunRedactor) Check(_ context.Context, in *CheckInput) *CheckResult {
	g.runs.Add(1)
	words := strings.Fields(contentString(in.Request.Messages[0].Content))
	for i, w := range words {
		if w[0] == 'a' {
			words[i] = "***"
		}
	}
	in.Request.Messages[0].Content, _ = json.Marshal(strings.Join(words, " "))
	return &CheckResult{Score: 1, InputRewritten: true, Message: "found"}
}

// ownLongRunRedactor always rewrites the request, as pii-detection with a
// remediation does.
type ownLongRunRedactor struct{ longRunRedactor }

func (ownLongRunRedactor) MutatesInput() bool    { return true }
func (ownLongRunRedactor) RewritesRequest() bool { return true }

func contentString(raw json.RawMessage) (text string) {
	_ = json.Unmarshal(raw, &text)
	return text
}

// The search for text that remains stops at the check's time limit, and that
// is a failure of the run that confirms the rewrite.
func TestKeyPolicyRedactWhoseSearchTakesTooLong(t *testing.T) {
	var long strings.Builder
	for i := 5; i < 1000; i++ {
		long.WriteString(strings.Repeat("a", i) + " x ")
	}
	for _, tc := range []struct {
		name, action  string
		own, failOpen bool
		code, want    string
	}{
		{name: "redact", action: "redact", code: "guardrail_unavailable", want: "blocked"},
		{name: "redact, fail_open", action: "redact", failOpen: true, want: "redacted"},
		{name: "remediation of its own", action: "log", own: true, failOpen: true, code: "remediation_unavailable", want: "blocked"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			policy := &tenant.KeyGuardrailPolicy{ID: "p", Name: "P", Mode: "enforce", KeyIDs: []string{"key-a"}, Checks: map[string]*tenant.GuardrailCheck{
				"secret-detection": {Enabled: true, Action: tc.action}}}
			var check Guardrail = longRunRedactor{secretRedactor{runs: &atomic.Int32{}}}
			if tc.own {
				check = ownLongRunRedactor{check.(longRunRedactor)}
			}
			p := keyTestPlugin(&tenant.GuardrailConfig{FailOpen: &tc.failOpen, TimeoutMs: 1000, KeyPolicies: []*tenant.KeyGuardrailPolicy{policy}},
				map[string]Guardrail{"secret-detection": check})
			wire := &longWire{}
			rc := kpWireContext(long.String(), &wire.kpWire)
			rc.PassThrough = wire
			defer rc.Release()
			start := time.Now()
			res := p.ProcessRequest(context.Background(), rc)
			if d := time.Since(start); d > 20*time.Second {
				t.Errorf("took %s with a limit of 1s", d)
			}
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

// longWire has a long word of the letter a in its body, in a field that no
// check reads.
type longWire struct{ kpWire }

func (w *longWire) Body() []byte { return []byte(w.sent + strings.Repeat("a", 8<<20)) }

func TestRemovedTextRemainsStopsWithItsContext(t *testing.T) {
	original, sent, before, after := remainsCase("one word", 1<<10)
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	if _, err := removedTextRemains(ctx, original, sent, before, after); !errors.Is(err, context.Canceled) {
		t.Errorf("got %v, want the error of the context", err)
	}
}
