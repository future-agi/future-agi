package secrets

import (
	"context"
	"encoding/json"
	"math/rand"
	"os"
	"reflect"
	"regexp/syntax"
	"slices"
	"strings"
	"testing"
	"unicode"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// matchWithout is a text that pattern can match and that holds none of needs,
// or false when there is none. It walks the compiled pattern: each state is an
// instruction and how much of a need the text before it ends with, and a path
// that completes a need is dropped. It takes every condition without a width
// (\b, ^) as met, so it can find a text too many and never one too few. A
// letter that is in no need stands as "?".
func matchWithout(t *testing.T, pattern string, needs []string) (string, bool) {
	t.Helper()
	parsed, err := syntax.Parse(pattern, syntax.Perl)
	if err != nil {
		t.Fatal(err)
	}
	prog, err := syntax.Compile(parsed.Simplify())
	if err != nil {
		t.Fatal(err)
	}
	letters := []rune(strings.Join(needs, ""))
	slices.Sort(letters)
	letters = slices.Compact(letters)
	type state struct {
		pc   uint32
		tail string // the longest end of the text that begins a need
	}
	seen := map[state]bool{}
	var walk func(s state, text string) (string, bool)
	walk = func(s state, text string) (string, bool) {
		if seen[s] {
			return "", false
		}
		seen[s] = true
		in := &prog.Inst[s.pc]
		switch in.Op {
		case syntax.InstMatch:
			return text, true
		case syntax.InstFail:
			return "", false
		case syntax.InstAlt, syntax.InstAltMatch:
			if found, ok := walk(state{in.Out, s.tail}, text); ok {
				return found, true
			}
			return walk(state{in.Arg, s.tail}, text)
		case syntax.InstCapture, syntax.InstNop, syntax.InstEmptyWidth:
			return walk(state{in.Out, s.tail}, text)
		}
		for _, r := range letters {
			if !in.MatchRune(r) {
				continue
			}
			tail := s.tail + string(r)
			if slices.ContainsFunc(needs, func(need string) bool { return strings.HasSuffix(tail, need) }) {
				continue
			}
			for !slices.ContainsFunc(needs, func(need string) bool { return strings.HasPrefix(need, tail) }) {
				tail = tail[1:]
			}
			if found, ok := walk(state{in.Out, tail}, text+string(r)); ok {
				return found, true
			}
		}
		if matchesAnother(in, letters) {
			return walk(state{in.Out, ""}, text+"?")
		}
		return "", false
	}
	return walk(state{uint32(prog.Start), ""}, "")
}

// matchesAnother says whether in matches a rune that is not in letters.
func matchesAnother(in *syntax.Inst, letters []rune) bool {
	if in.Op == syntax.InstRuneAny || in.Op == syntax.InstRuneAnyNotNL {
		return true
	}
	ranges := in.Rune
	if len(ranges) == 1 {
		first := ranges[0]
		ranges = []rune{first, first}
		if syntax.Flags(in.Arg)&syntax.FoldCase != 0 {
			for r := unicode.SimpleFold(first); r != first; r = unicode.SimpleFold(r) {
				ranges = append(ranges, r, r)
			}
		}
	}
	for i := 0; i < len(ranges); i += 2 {
		for r := ranges[i]; r <= ranges[i+1]; r++ {
			if !slices.Contains(letters, r) {
				return true
			}
		}
	}
	return false
}

// No default pattern can match a text that holds none of its needs. Each need
// is wanted: without it, or with a longer one in its place, the walk finds a
// text that the search would miss.
func TestDefaultPatterns_NoMatchWithoutANeed(t *testing.T) {
	patterns, allNeeds := defaultPatterns(), patternNeeds()
	for name := range allNeeds {
		if patterns[name] == "" {
			t.Errorf("%s: needs of no pattern", name)
		}
	}
	for name, pattern := range patterns {
		needs := allNeeds[name]
		if len(needs) == 0 {
			t.Errorf("%s: no needs, so its pattern runs on every text", name)
		}
		if text, ok := matchWithout(t, pattern, needs); ok {
			t.Errorf("%s: it can match %q, which holds none of %q", name, text, needs)
		}
		for i, need := range needs {
			if _, ok := matchWithout(t, pattern, slices.Delete(slices.Clone(needs), i, i+1)); !ok {
				t.Errorf("%s: %q is not wanted", name, need)
			}
			longer := slices.Clone(needs)
			longer[i] = need + "\x00"
			if _, ok := matchWithout(t, pattern, longer); !ok {
				t.Errorf("%s: the walk takes %q, which no match holds, for a need", name, longer[i])
			}
		}
	}
	// Words are no need of a pattern that ignores case.
	for name, words := range map[string][]string{
		"password_assign": {"password", "PASSWORD", "passwd", "PASSWD", "pwd", "PWD", "secret", "SECRET"},
		"aws_secret_key":  {"key", "KEY", "Key"},
	} {
		if _, ok := matchWithout(t, patterns[name], words); !ok {
			t.Errorf("%s: the walk takes %q for its needs", name, words)
		}
	}
}

// The search for a needed text changes no result: with it and without it a
// check finds the same secrets at the same positions and leaves the same
// request, in messages, in tools and in a long document.
func TestSecretsCheck_TheSearchForANeedChangesNoResult(t *testing.T) {
	long, err := os.ReadFile("../../../README.md")
	if err != nil {
		t.Fatal(err)
	}
	const token = "abcdefghijklmnopqrstuvwxyz0123456789ABCD"
	secret := map[string]string{
		"aws_access_key":    "AKIA" + "QZ7RT2MWX5VB3KNP",
		"aws_secret_key":    "aws_\u017fecret_acce\u017fs_\u212aey = " + token,
		"github_token":      "github_pat_" + token,
		"gitlab_token":      "glpat-" + token,
		"slack_token":       "xoxr-" + token,
		"stripe_key":        "pk_test_" + token,
		"openai_key":        "sk-svcacct-" + token,
		"private_key":       "-----BEGIN\nPGP  PRIVATE KEY BLOCK-----",
		"connection_string": "amqp://u:p@h",
		"jwt":               "eyJ" + token + "." + token + "." + token,
		"password_assign":   "pa\u017f\u017fword=hunter2hunter2",
	}
	doc := string(long[:50_000])
	var texts []string
	for name := range defaultPatterns() {
		if secret[name] == "" {
			t.Fatalf("no text for %s", name)
		}
		texts = append(texts, secret[name], "SECRET_\u212aEY:"+token+" "+secret[name])
		at := strings.Index(doc[len(doc)*len(texts)/40:], "\n") + len(doc)*len(texts)/40
		doc = doc[:at] + " " + secret[name] + " " + doc[at:]
	}
	texts = append(texts, doc)
	pieces := []string{"AKIA", "QZ7RT2MWX5VB3KNP", "gh", "ghu_", "github_pat_", "glpat-", "xox", "b-", "sk", "_live_", "-", "proj-", token, "postgres", "://", "u:p@h",
		"eyJ", ".", "pa\u017f\u017fword", "PWD", "secret", "_", "\u212aEY", "KEY", "=", ":", " ", "\n", "-----", "BEGIN ", "RSA ", "PRIVATE KEY", "\u00e9"}
	r := rand.New(rand.NewSource(7))
	for range 600 {
		var sb strings.Builder
		for range 1 + r.Intn(8) {
			sb.WriteString(pieces[r.Intn(len(pieces))])
		}
		texts = append(texts, sb.String())
	}

	request := func(text string) *models.ChatCompletionRequest {
		quoted, _ := json.Marshal(text)
		part, _ := json.Marshal([]map[string]string{{"type": "text", "text": text}})
		return &models.ChatCompletionRequest{
			Messages: []models.Message{{Role: "user", Content: quoted}, {Role: "user", Content: part}},
			Tools: []models.Tool{{Type: "function", Function: models.ToolFunction{Name: "f", Description: text,
				Parameters: json.RawMessage(`{"properties":{"a":{"description":` + string(quoted) + `,"enum":[` + string(quoted) + `]}}}`)}}},
		}
	}
	for _, cfg := range []map[string]interface{}{nil, {"types": []interface{}{"private_key", "password_assign"}}} {
		searched, always := New(cfg), New(cfg)
		for i := range always.detectors {
			always.detectors[i].needs = nil
		}
		found := map[string]bool{}
		for i, text := range texts {
			spans := always.detectSpans(nil, text, RemediationMask)
			for _, m := range spans {
				found[m.SecretType] = true
			}
			if got := searched.detectSpans(nil, text, RemediationMask); !reflect.DeepEqual(got, spans) {
				t.Fatalf("text %d: found %v, want %v", i, got, spans)
			}
			if got, want := searched.detectKinds(nil, text), uniqueTypes(spans); !slices.Equal(got, want) {
				t.Fatalf("text %d: found the kinds %v, want %v", i, got, want)
			}
			for _, action := range []guardrails.Action{guardrails.ActionBlock, guardrails.ActionRedact} {
				if action == guardrails.ActionBlock && i > 100 {
					continue // it reads the same texts, joined
				}
				got, want := request(text), request(text)
				gotResult := searched.Check(context.Background(), &guardrails.CheckInput{Request: got, Action: action})
				wantResult := always.Check(context.Background(), &guardrails.CheckInput{Request: want, Action: action})
				if !reflect.DeepEqual(gotResult, wantResult) || !reflect.DeepEqual(got, want) {
					t.Fatalf("text %d, action %v: result %v, want %v", i, action, gotResult, wantResult)
				}
			}
		}
		for _, d := range searched.detectors {
			if !found[d.secretType] {
				t.Errorf("%s: no text holds one, so nothing was compared", d.secretType)
			}
		}
	}
}

// Letters outside a-z that a pattern without a case takes for s and k do not
// hide a secret from the search.
func TestSecretsRedact_FindsLettersOutsideAToZ(t *testing.T) {
	const value = "abcdefghijklmnopqrstuvwxyz0123456789ABCD"
	for _, text := range []string{"pa\u017f\u017fword=hunter2hunter2", "\u017fecret: hunter2hunter2", "secret_\u212aey=" + value, "\u017fecret_\u212aEY:" + value} {
		content, _ := json.Marshal(text)
		req := &models.ChatCompletionRequest{Messages: []models.Message{{Role: "user", Content: content}}}
		res := New(nil).Check(context.Background(), &guardrails.CheckInput{Request: req, Action: guardrails.ActionRedact})
		if sent := string(req.Messages[0].Content); res.Pass || strings.Contains(sent, "hunter2") || strings.Contains(sent, value) {
			t.Errorf("%q: pass %v, sent %s", text, res.Pass, sent)
		}
	}
}
