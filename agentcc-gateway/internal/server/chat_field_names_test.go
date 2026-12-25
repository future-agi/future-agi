package server

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"slices"
	"strings"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// chatFieldValues has two values for each field of a chat body that is read in
// every spelling.
var chatFieldValues = []struct{ name, value, second string }{
	{"temperature", `0.5`, `"hot"`}, {"top_p", `0.5`, `0.7`}, {"n", `1`, `2`},
	{"stream_options", `{"include_usage":true}`, `7`}, {"stop", `"END"`, `["A"]`},
	{"max_tokens", `10`, `"many"`}, {"max_completion_tokens", `20`, `30`},
	{"presence_penalty", `0.1`, `0.2`}, {"frequency_penalty", `0.1`, `0.2`},
	{"logit_bias", `{"5":1}`, `{"5":"x"}`}, {"logprobs", `true`, `false`}, {"top_logprobs", `2`, `3`},
	{"user", `"u-1"`, `"u-2"`}, {"seed", `1`, `2`},
	{"tools", `[{"type":"function","function":{"name":"lookup","parameters":{"type":"object"}}}]`, `7`},
	{"tool_choice", `"auto"`, `"none"`}, {"parallel_tool_calls", `true`, `false`},
	{"response_format", `{"type":"json_object"}`, `{"type":"text"}`}, {"service_tier", `"auto"`, `"flex"`},
	{"modalities", `["text"]`, `["text","audio"]`}, {"audio", `{"voice":"alloy","format":"wav"}`, `7`},
	{"metadata", `{"a":"1"}`, `{"a":"2"}`},
	{"functions", `[{"name":"lookup","parameters":{"type":"object"}}]`, `[]`}, {"function_call", `"auto"`, `"none"`},
	{"web_search_options", `{}`, `{"search_context_size":"low"}`}, {"search_parameters", `{"mode":"on"}`, `{}`},
	{"reasoning", `{"max_tokens":100}`, `{"effort":"low"}`}, {"reasoning_effort", `"low"`, `"high"`},
	{"thinking", `{"type":"enabled"}`, `{"type":"disabled"}`}, {"thinking_budget", `100`, `200`},
	{"output_config", `{"effort":"low"}`, `{}`}, {"verbosity", `"low"`, `"high"`},
	{"usage", `{"include":true}`, `{"include":false}`}, {"store", `true`, `false`},
	{"prompt_cache_key", `"k-1"`, `"k-2"`}, {"safety_identifier", `"s-1"`, `"s-2"`},
	{"top_k", `3`, `4`}, {"repetition_penalty", `1.1`, `1.2`},
	{"extra_body", `{"top_k":3}`, `7`}, {"provider", `{"order":["openai"]}`, `7`},
	{"providerOptions", `{"gateway":{"order":["openai"]}}`, `7`}, {"models", `["gpt-5.5"]`, `7`},
	{"fallbacks", `[{"model":"gpt-5.5"}]`, `7`}, {"route", `"fallback"`, `7`}, {"plugins", `[{"id":"web"}]`, `7`},
	{"transforms", `["middle-out"]`, `7`}, {"preset", `"p"`, `7`}, {"caching", `"auto"`, `7`},
}

func otherSpelling(name string) string {
	if upper := strings.ToUpper(name); upper != name {
		return upper
	}
	return strings.ToLower(name)
}

// sameInEverySpelling compares send of each field, and of many fields at once,
// under another spelling with send under the exact name.
func sameInEverySpelling(t *testing.T, together []string, send func(fields string) string) {
	t.Helper()
	member := func(name, value string) string { return fmt.Sprintf(`,"%s":%s`, name, value) }
	served := 0
	compare := func(name, exact string, others ...string) {
		want := send(exact)
		if strings.HasPrefix(want, "200 ") {
			served++
		}
		for _, other := range others {
			if got := send(other); got != want {
				t.Errorf("%s, %s:\n got %.600s\nwant %.600s", name, other, got, want)
			}
		}
	}
	var exact, other strings.Builder
	for _, f := range chatFieldValues {
		up := otherSpelling(f.name)
		compare(f.name, member(f.name, f.value),
			member(up, f.value), member(f.name, f.value)+member(up, f.second), member(up, f.second)+member(f.name, f.value))
		compare(f.name, member(f.name, f.second), member(up, f.second))
		if slices.Contains(together, f.name) {
			exact.WriteString(member(f.name, f.value))
			other.WriteString(member(up, f.value))
		}
	}
	if served < 10 {
		t.Errorf("%d fields were served, the comparison says little", served)
	}
	all := served
	compare("many fields", exact.String(), other.String())
	if served == all {
		t.Errorf("many fields: not served: %.600s", send(exact.String()))
	}
}

func TestChatCallIsTheSameInEverySpelling(t *testing.T) {
	send := oneFieldSend(t, "off")
	chat := oneFieldRoutes[0]
	sameInEverySpelling(t, []string{
		"temperature", "top_p", "n", "stop", "max_completion_tokens", "presence_penalty", "frequency_penalty", "logit_bias",
		"logprobs", "top_logprobs", "user", "seed", "tools", "tool_choice", "parallel_tool_calls", "response_format",
		"service_tier", "metadata", "reasoning_effort", "verbosity", "store", "prompt_cache_key", "safety_identifier", "extra_body",
	}, func(fields string) string { return send(chat.path, chat.body, fields) })
}

func TestCreditChatCallIsTheSameInEverySpelling(t *testing.T) {
	g := newLimitGateway(t, managedOptIn())
	g.grant(t, "org-m", plentyMicros)
	var (
		sentMu sync.Mutex
		sent   []byte
	)
	next := g.managed.Server.Config.Handler
	g.managed.Server.Config.Handler = http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodPost {
			body, _ := io.ReadAll(r.Body)
			r.Body = io.NopCloser(bytes.NewReader(body))
			sentMu.Lock()
			sent = body
			sentMu.Unlock()
		}
		next.ServeHTTP(w, r)
	})
	var held int64
	g.srv.handlers.hookObserver = func(hook, _ string, _ *models.RequestContext) {
		if hook == hookRewriteUpstream {
			held = g.account(t, "org-m").HeldMicros
		}
	}
	sameInEverySpelling(t, []string{
		"temperature", "top_p", "n", "stop", "max_tokens", "presence_penalty", "frequency_penalty", "logit_bias", "user", "seed",
		"tools", "tool_choice", "parallel_tool_calls", "response_format", "metadata", "usage", "top_k", "repetition_penalty", "extra_body",
	}, func(fields string) string {
		sentMu.Lock()
		sent = nil
		sentMu.Unlock()
		held = 0
		before := g.account(t, "org-m").SpentMicros
		w := g.chat(t, limitBody(limitModel, fields, false), nil)
		var refusal struct {
			Error struct{ Code, Param, Message string }
		}
		_ = json.Unmarshal(w.Body.Bytes(), &refusal)
		sentMu.Lock()
		gotSent := sent
		sentMu.Unlock()
		return fmt.Sprintf("%d %v held %d charged %d sent %s", w.Code, refusal.Error, held, g.account(t, "org-m").SpentMicros-before, gotSent)
	})
}
