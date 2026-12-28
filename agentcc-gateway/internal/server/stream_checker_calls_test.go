package server

import (
	"context"
	"fmt"
	"net/http"
	"slices"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/toolperm"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// The streaming checker reads a chat stream's text. In stop mode, which holds
// the stream, the rules in the config file also read what the checker does
// not: a tool call in either form, a refusal and an audio transcript. The
// answer they get does not depend on whether the request log keeps bodies.

// stopChecker reads the whole text once, at the stream's end.
func stopChecker() *config.StreamingGuardrailConfig {
	return &config.StreamingGuardrailConfig{Enabled: true, CheckInterval: 1 << 20, FailureAction: "stop"}
}

// eachCapture runs f with the request log keeping no bodies, and keeping them.
func eachCapture(t *testing.T, name string, f func(t *testing.T, capture bool)) {
	for _, capture := range []bool{false, true} {
		t.Run(fmt.Sprintf("%s/log keeps bodies %t", name, capture), func(t *testing.T) { f(t, capture) })
	}
}

func assertServedStream(t *testing.T, code int, body, want string) {
	t.Helper()
	if _, at := streamErrorAt(sseEvents(body)); code != http.StatusOK || at >= 0 || !strings.Contains(body, want) || !strings.Contains(body, "[DONE]") {
		t.Errorf("status %d, body %s; want the whole stream with %s", code, body, want)
	}
}

func TestStreamCheckerStop_AForbiddenCallIsWithheld(t *testing.T) {
	for _, form := range answerCallForms {
		eachCapture(t, form.name, func(t *testing.T, capture bool) {
			setup := answerToolRule(callingUpstream(form.message, form.delta, "tool_calls"))
			setup.streaming, setup.capture = stopChecker(), capture
			g := newPostBlockGateway(t, setup)
			_, body := g.do(t, "/v1/chat/completions", answerChatBody(true))
			if strings.Contains(body, `"arguments"`) {
				t.Errorf("the client got the call: %s", body)
			}
			assertStreamEndsWithGuardrailError(t, body, "content_blocked")
			assertBlockLogged(t, g.entry(t), toolPermissions)
		})
	}
}

// A rule that does not block reads the call too, and the log shows its match.
func TestStreamCheckerStop_ALogRuleRecordsTheCall(t *testing.T) {
	for _, form := range answerCallForms {
		eachCapture(t, form.name, func(t *testing.T, capture bool) {
			setup := answerToolRule(callingUpstream(form.message, form.delta, "tool_calls"))
			setup.streaming, setup.capture, setup.action = stopChecker(), capture, "log"
			g := newPostBlockGateway(t, setup)
			code, body := g.do(t, "/v1/chat/completions", answerChatBody(true))
			assertServedStream(t, code, body, form.delta)
			results, _ := g.entry(t)["guardrail_results"].([]any)
			if len(results) != 1 || results[0].(map[string]any)["name"] != toolPermissions {
				t.Errorf("the log lists %v, want one match of %s", results, toolPermissions)
			}
		})
	}
}

func TestStreamCheckerStop_AnAllowedCallIsServed(t *testing.T) {
	for name, call := range map[string]string{
		"tool_calls":    `"tool_calls":[{"index":0,"id":"c1","type":"function","function":{"name":"lookup","arguments":"{\"id\":7}"}}]`,
		"function_call": `"function_call":{"name":"lookup","arguments":"{\"id\":7}"}`,
	} {
		eachCapture(t, name, func(t *testing.T, capture bool) {
			setup := answerToolRule(callingUpstream(call, call, "tool_calls"))
			setup.streaming, setup.capture = stopChecker(), capture
			g := newPostBlockGateway(t, setup)
			code, body := g.do(t, "/v1/chat/completions", answerChatBody(true))
			assertServedStream(t, code, body, call)
		})
	}
}

// A call cut off by the token limit, or by the stream's end, cannot be read
// whole.
func TestStreamCheckerStop_ACutOffCallIsRefused(t *testing.T) {
	const call = `"tool_calls":[{"index":0,"id":"c1","type":"function","function":{"name":"lookup","arguments":"{\"id"}}]`
	for _, finish := range []string{"length", ""} {
		eachCapture(t, "finish reason "+finish, func(t *testing.T, capture bool) {
			setup := answerToolRule(callingUpstream(call, call, finish))
			setup.streaming, setup.capture = stopChecker(), capture
			g := newPostBlockGateway(t, setup)
			_, body := g.do(t, "/v1/chat/completions", answerChatBody(true))
			if strings.Contains(body, `"arguments"`) {
				t.Errorf("the client got the call: %s", body)
			}
			assertStreamEndsWithGuardrailError(t, body, "answer_unavailable")
			assertBlockLogged(t, g.entry(t), "")
		})
	}
}

func TestStreamCheckerStop_ARefusalAndATranscriptAreRead(t *testing.T) {
	cases := refusalAudioCases()
	for message, want := range map[string]string{
		"refusal": "", "refusal-leak": "content_blocked",
		"audio": "", "audio-leak": "content_blocked", "audio-bare": "answer_unavailable",
	} {
		m := cases[message]
		eachCapture(t, m.name, func(t *testing.T, capture bool) {
			g := newPostBlockGateway(t, postBlockSetup{staticRule: leakageCheck, capture: capture,
				streaming: stopChecker(), upstream: refusalAudioUpstream(m)})
			code, body := g.chat(t, true)
			if want == "" {
				assertServedStream(t, code, body, m.mark)
				return
			}
			if strings.Contains(body, m.mark) {
				t.Errorf("the refused answer was served: %s", body)
			}
			assertStreamEndsWithGuardrailError(t, body, want)
			assertBlockLogged(t, g.entry(t), leakageCheck)
		})
	}
}

// countingRule blocks an answer whose text has the word "forbidden" in it, and
// counts the answers it reads.
type countingRule struct{ answers atomic.Int32 }

func (c *countingRule) Name() string            { return leakageCheck }
func (c *countingRule) Stage() guardrails.Stage { return guardrails.StagePost }
func (c *countingRule) Check(_ context.Context, in *guardrails.CheckInput) *guardrails.CheckResult {
	if len(in.Response.Choices) > 0 {
		c.answers.Add(1)
	}
	for _, choice := range in.Response.Choices {
		if strings.Contains(string(choice.Message.Content), "forbidden") {
			return &guardrails.CheckResult{Pass: false, Score: 1, Message: "forbidden"}
		}
	}
	return &guardrails.CheckResult{Pass: true}
}

// The checker has read a text answer: the rules do not read it again at the
// stream's end, and a cut-off text is served as before.
func TestStreamCheckerStop_ATextIsReadOnce(t *testing.T) {
	for _, finish := range []string{"stop", "length", ""} {
		t.Run("finish reason "+finish, func(t *testing.T) {
			rule := &countingRule{}
			const text = `"content":"Hello there."`
			g := newPostBlockGateway(t, postBlockSetup{staticRule: leakageCheck, streaming: stopChecker(),
				checks: map[string]guardrails.Guardrail{leakageCheck: rule}, upstream: callingUpstream(text, text, finish)})
			code, body := g.do(t, "/v1/chat/completions", answerChatBody(true))
			assertServedStream(t, code, body, "Hello there.")
			if e := g.entry(t); e["status_code"] != float64(http.StatusOK) {
				t.Errorf("the log records %v, want 200", e["status_code"])
			}
			if n := rule.answers.Load(); n != 1 {
				t.Errorf("the rule read the text %d times, want 1", n)
			}
		})
	}
}

// blockResults are the entry's guardrail results that are no Monitor match,
// which log ingestion counts as an enforcement.
func blockResults(e map[string]any) (blocks []map[string]any) {
	results, _ := e["guardrail_results"].([]any)
	for _, r := range results {
		if result, _ := r.(map[string]any); result["mode"] != "monitor" {
			blocks = append(blocks, result)
		}
	}
	return blocks
}

func assertOneBlock(t *testing.T, e map[string]any) {
	t.Helper()
	assertBlockLogged(t, e, leakageCheck)
	if body := e["response_body"]; body != nil {
		t.Errorf("the log keeps the blocked answer: %v", body)
	}
	if meta, _ := e["metadata"].(map[string]any); meta["answer_unavailable"] != nil {
		t.Errorf("the log says the answer could not be read (%v); the checker read and blocked it", meta["answer_unavailable"])
	}
	blocks := blockResults(e)
	if len(blocks) != 1 || blocks[0]["name"] != leakageCheck || blocks[0]["action"] != "block" || blocks[0]["message"] == "" {
		t.Errorf("the log lists the blocks %v, want one by %s", blocks, leakageCheck)
	}
}

// A block by the checker is in the log once, with the rule's name, whatever
// else the answer holds and wherever in the stream the checker stops it.
func TestStreamCheckerStop_ABlockIsLoggedOnce(t *testing.T) {
	const call = `,"tool_calls":[{"index":0,"id":"c1","type":"function","function":{"name":"lookup","arguments":"{}"}}]`
	const bareAudio = `,"audio":{"id":"a1","data":"SGVsbG8="}`
	for name, extra := range map[string]string{"a text": "", "a text and a call": call, "a text and audio": bareAudio} {
		for _, interval := range []int{1, 1 << 20} {
			eachCapture(t, fmt.Sprintf("%s/interval %d", name, interval), func(t *testing.T, capture bool) {
				rule := &countingRule{}
				answer := `"content":"forbidden"` + extra
				checker := stopChecker()
				checker.CheckInterval = interval
				g := newPostBlockGateway(t, postBlockSetup{staticRule: leakageCheck, streaming: checker, capture: capture,
					checks: map[string]guardrails.Guardrail{leakageCheck: rule}, upstream: callingUpstream(answer, answer, "stop")})
				_, body := g.do(t, "/v1/chat/completions", answerChatBody(true))
				assertStreamEndsWithGuardrailError(t, body, "stream_blocked")
				if strings.Contains(body, "forbidden\"}") {
					t.Errorf("the client got the text: %s", body)
				}
				assertOneBlock(t, g.entry(t))
				if n := rule.answers.Load(); n != 1 {
					t.Errorf("the rule read the answer %d times, want 1", n)
				}
			})
		}
	}
}

// An organization's check does not read an answer that the checker has refused:
// the log has the checker's block only.
func TestStreamCheckerStop_ABlockIsLoggedOnceBesideAnOrgCheck(t *testing.T) {
	const answer = `"content":"forbidden"`
	eachCapture(t, "org check", func(t *testing.T, capture bool) {
		g := newPostBlockGateway(t, postBlockSetup{staticRule: leakageCheck, streaming: stopChecker(), capture: capture,
			checks:    map[string]guardrails.Guardrail{leakageCheck: &countingRule{}, answerBlockRule: answerBlocker{}},
			orgChecks: map[string]*tenant.GuardrailCheck{answerBlockRule: {Enabled: true, Action: "block", ConfidenceThreshold: 0.5}},
			upstream:  callingUpstream(answer, answer, "stop")})
		_, body := g.do(t, "/v1/chat/completions", answerChatBody(true))
		assertStreamEndsWithGuardrailError(t, body, "stream_blocked")
		e := g.entry(t)
		assertOneBlock(t, e)
		if msg, _ := e["error_message"].(string); msg != "forbidden" {
			t.Errorf("the log's error is %q, want the checker's, which the client got", msg)
		}
	})
}

// matchesRequest is a check on the request that always matches.
type matchesRequest struct{}

func (matchesRequest) Name() string            { return "monitored" }
func (matchesRequest) Stage() guardrails.Stage { return guardrails.StagePre }
func (matchesRequest) Check(context.Context, *guardrails.CheckInput) *guardrails.CheckResult {
	return &guardrails.CheckResult{Pass: false, Score: 1, Message: "matched"}
}

// Beside a Monitor match, the block is what tells log ingestion that a
// guardrail acted on the request, and it is there once. A stream the rules let
// through has only the match.
func TestStreamCheckerStop_ABlockShowsBesideAMonitorMatch(t *testing.T) {
	for text, blocked := range map[string]bool{"forbidden": true, "Hello there.": false} {
		eachCapture(t, text, func(t *testing.T, capture bool) {
			answer := fmt.Sprintf(`"content":%q`, text)
			g := newPostBlockGateway(t, postBlockSetup{staticRule: leakageCheck, streaming: stopChecker(), capture: capture,
				checks: map[string]guardrails.Guardrail{leakageCheck: &countingRule{}, "monitored": matchesRequest{}},
				keyPolicies: []*tenant.KeyGuardrailPolicy{{ID: "p1", Name: "p1", Mode: "monitor", KeyIDs: []string{"cfg_1"},
					Checks: map[string]*tenant.GuardrailCheck{"monitored": {Enabled: true, Action: "block", ConfidenceThreshold: 0.5}}}},
				upstream: callingUpstream(answer, answer, "stop")})
			g.do(t, "/v1/chat/completions", answerChatBody(true))
			e := g.entry(t)
			results, _ := e["guardrail_results"].([]any)
			if n := len(results) - len(blockResults(e)); n != 1 {
				t.Errorf("the log lists %d Monitor matches, want 1: %v", n, results)
			}
			if blocked {
				assertOneBlock(t, e)
			} else if blocks := blockResults(e); len(blocks) != 0 {
				t.Errorf("the log of a served stream lists the blocks %v", blocks)
			}
		})
	}
}

// A stream the checker blocks is charged as the same stream served: the
// provider answered it.
func TestStreamCheckerStop_ABlockedStreamIsChargedAsServed(t *testing.T) {
	upstream := func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		for _, rest := range []string{
			`"choices":[{"index":0,"delta":{"content":"forbidden"}}]`,
			`"choices":[{"index":0,"delta":{},"finish_reason":"stop"}],"usage":{"prompt_tokens":1000,"completion_tokens":500,"total_tokens":1500}`,
		} {
			fmt.Fprintf(w, "data: {\"id\":\"c1\",\"object\":\"chat.completion.chunk\",\"created\":1760000000,\"model\":\"gpt-4o\",%s}\n\n", rest)
		}
		fmt.Fprint(w, "data: [DONE]\n\n")
	}
	charge := func(t *testing.T, action string, capture bool) string {
		g := newPostBlockGateway(t, postBlockSetup{staticRule: leakageCheck, action: action, streaming: stopChecker(), priced: true, capture: capture,
			checks: map[string]guardrails.Guardrail{leakageCheck: &countingRule{}}, upstream: upstream})
		_, body := g.do(t, "/v1/chat/completions", answerChatBody(true))
		if blocked := strings.Contains(body, "stream_blocked"); blocked != (action == "block") {
			t.Fatalf("action %s: blocked %t; body %s", action, blocked, body)
		}
		e := g.entry(t)
		return fmt.Sprint("cost ", e["cost"], ", tokens ", e["prompt_tokens"], " and ", e["completion_tokens"])
	}
	eachCapture(t, "charge", func(t *testing.T, capture bool) {
		served, blocked := charge(t, "log", capture), charge(t, "block", capture)
		if want := "cost 0.0075, tokens 1000 and 500"; served != want || blocked != want {
			t.Errorf("a blocked stream is charged %s, a served one %s, want %s", blocked, served, want)
		}
	})
}

// choicesUpstream streams each part, a choice's index and a piece of its text.
func choicesUpstream(parts ...[2]string) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		for _, part := range parts {
			fmt.Fprintf(w, "data: {\"id\":\"c1\",\"object\":\"chat.completion.chunk\",\"created\":1760000000,\"model\":\"gpt-4o\",\"choices\":[{\"index\":%s,\"delta\":{\"content\":%q}}]}\n\n", part[0], part[1])
		}
		fmt.Fprint(w, "data: [DONE]\n\n")
	}
}

// Each choice's text is read on its own, as it is with no streaming checker.
func TestStreamChecker_ReadsEachChoiceOnItsOwn(t *testing.T) {
	for _, tc := range []struct {
		name    string
		parts   [][2]string
		blocked bool
	}{
		{"one choice split by the other's text", [][2]string{{"0", "forb"}, {"1", "Hello there."}, {"0", "idden"}}, true},
		{"the later choice", [][2]string{{"1", "forb"}, {"0", "Hello there."}, {"1", "idden"}}, true},
		{"two clean choices that only match when joined", [][2]string{{"0", "forb"}, {"1", "idden"}}, false},
	} {
		for _, interval := range []int{0, 1, 1 << 20} {
			t.Run(fmt.Sprintf("%s/interval %d", tc.name, interval), func(t *testing.T) {
				setup := postBlockSetup{staticRule: leakageCheck, checks: map[string]guardrails.Guardrail{leakageCheck: &countingRule{}},
					upstream: choicesUpstream(tc.parts...)}
				if interval > 0 { // 0: no streaming checker
					setup.streaming = stopChecker()
					setup.streaming.CheckInterval = interval
				}
				g := newPostBlockGateway(t, setup)
				_, body := g.do(t, "/v1/chat/completions", answerChatBody(true))
				if _, at := streamErrorAt(sseEvents(body)); (at >= 0) != tc.blocked {
					t.Errorf("blocked %t, want %t; body %s", at >= 0, tc.blocked, body)
				}
			})
		}
	}
}

// In disclaimer mode the stream is not held: a call goes out as it comes.
func TestStreamCheckerDisclaimer_ACallIsNotHeld(t *testing.T) {
	form := answerCallForms[0]
	setup := answerToolRule(callingUpstream(form.message, form.delta, "tool_calls"))
	setup.streaming = stopChecker()
	setup.streaming.FailureAction = "disclaimer"
	g := newPostBlockGateway(t, setup)
	code, body := g.do(t, "/v1/chat/completions", answerChatBody(true))
	assertServedStream(t, code, body, form.delta)
	if e := g.entry(t); e["status_code"] != float64(http.StatusOK) {
		t.Errorf("the log records %v, want 200", e["status_code"])
	}
}

// chunksUpstream streams a call in chunks, each a choice of its own chunk, and
// ends with the finish reason tool_calls.
func chunksUpstream(chunks ...string) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		for _, choice := range append(slices.Clip(chunks), `{"index":0,"delta":{},"finish_reason":"tool_calls"}`) {
			fmt.Fprintf(w, "data: {\"id\":\"c1\",\"object\":\"chat.completion.chunk\",\"created\":1760000000,\"model\":\"gpt-4o\",\"choices\":[%s]}\n\n", choice)
		}
		fmt.Fprint(w, "data: [DONE]\n\n")
	}
}

func toolChunk(idAndType, name, args string) string {
	return fmt.Sprintf(`{"index":0,"delta":{"tool_calls":[{"index":0,%s"function":{"name":%q,"arguments":%q}}]}}`, idAndType, name, args)
}

func functionChunk(name, args string) string {
	return fmt.Sprintf(`{"index":0,"delta":{"function_call":{"name":%q,"arguments":%q}}}`, name, args)
}

// heldBy lists what can hold a stream for the rules: the rules themselves,
// with the streaming checker off and on.
func heldBy() map[string]*config.StreamingGuardrailConfig {
	return map[string]*config.StreamingGuardrailConfig{"checker off": nil, "checker on": stopChecker()}
}

// The checks read a call's name and its arguments. A finished call without an
// id or a type can be read whole, so its name decides.
func TestAnswerCheck_ACallWithoutAnIDOrATypeIsReadByItsName(t *testing.T) {
	const id, fn = `"id":"c1",`, `"type":"function",`
	for form, chunks := range map[string]func(name string) []string{
		"no id":   func(name string) []string { return []string{toolChunk(fn, name, ""), toolChunk("", "", "{}")} },
		"no type": func(name string) []string { return []string{toolChunk(id, name, ""), toolChunk("", "", "{}")} },
		"neither": func(name string) []string { return []string{toolChunk("", name, "{}")} },
		"the id after the name": func(name string) []string {
			return []string{toolChunk("", name[:3], ""), toolChunk(id+fn, name[3:], "{}")}
		},
		"no id, the name again": func(name string) []string {
			return []string{toolChunk("", name, ""), toolChunk("", name, ""), toolChunk("", name, "{"), toolChunk("", name, "}"), toolChunk("", name, "")}
		},
		"function_call, a name in two parts": func(name string) []string {
			return []string{functionChunk(name[:3], ""), functionChunk(name[3:], ""), functionChunk("", "{}")}
		},
		"function_call, the name again": func(name string) []string {
			return []string{functionChunk(name, ""), functionChunk(name, ""), functionChunk("", "{}")}
		},
	} {
		for held, streaming := range heldBy() {
			t.Run(form+"/"+held, func(t *testing.T) {
				do := func(name string) (*postBlockGateway, int, string) {
					setup := answerToolRule(chunksUpstream(chunks(name)...))
					setup.streaming = streaming
					g := newPostBlockGateway(t, setup)
					code, body := g.do(t, "/v1/chat/completions", answerChatBody(true))
					return g, code, body
				}
				_, code, body := do("lookup")
				assertServedStream(t, code, body, `"arguments"`)
				g, _, body := do("delete_all")
				if strings.Contains(body, `"arguments"`) {
					t.Errorf("the client got the call: %s", body)
				}
				assertStreamEndsWithGuardrailError(t, body, "content_blocked")
				assertBlockLogged(t, g.entry(t), toolPermissions)
			})
		}
	}
}

// Calls that the checks cannot tell apart, or whose type they do not know, are
// refused, by a rule that lists forbidden tools and by one that lists allowed
// tools.
func TestAnswerCheck_ACallThatCannotBeReadIsRefused(t *testing.T) {
	const id, fn = `"id":"c1",`, `"type":"function",`
	for name, chunks := range map[string][]string{
		"another type":                                    {toolChunk(id+`"type":"custom",`, "lookup", "{}")},
		"two calls at one index, no ids":                  {toolChunk(fn, "lookup", "{}"), toolChunk(fn, "delete_all", "{}")},
		"two calls at one index, no arguments first":      {toolChunk(fn, "lookup", ""), toolChunk(fn, "delete_all", "{}")},
		"two calls at one index, no arguments":            {toolChunk(fn, "lookup", ""), toolChunk(fn, "delete_all", "")},
		"two calls at one index, the first with id":       {toolChunk(id+fn, "lookup", "{}"), toolChunk(fn, "delete_all", "{}")},
		"two calls at one index, no arguments second":     {toolChunk(id+fn, "lookup", "{}"), toolChunk(fn, "delete_all", "")},
		"function_call, no arguments second":              {functionChunk("lookup", "{}"), functionChunk("delete_all", "")},
		"three calls at one index":                        {toolChunk(id+fn, "lookup", "{}"), toolChunk(fn, "delete_all", "{}"), toolChunk(fn, "lookup", "")},
		"two calls at one index, the first name in parts": {toolChunk(id+fn, "delete_all", ""), toolChunk("", "_safe", ""), toolChunk("", "", "{}"), toolChunk(fn, "delete_all", "{}")},
		"white space after the second name":               {toolChunk(id+fn, "lookup", "{}"), toolChunk(fn, "delete_all", ""), toolChunk("", "", " \n")},
		"no name":                                         {toolChunk(id+fn, "", "{}")},
		"function_call, no name":                          {functionChunk("", "{}")},
		"function_call, two names":                        {functionChunk("lookup", "{}"), functionChunk("delete_all", "{}")},
	} {
		for held, streaming := range heldBy() {
			for mode, tools := range map[string]any{"denylist": legacyForbidden, "allowlist": []any{"lookup", "delete_all"}} {
				t.Run(name+"/"+held+"/"+mode, func(t *testing.T) {
					setup := answerToolRule(chunksUpstream(chunks...))
					setup.streaming = streaming
					setup.checks[toolPermissions] = toolperm.New(toolPermissions, map[string]any{"mode": mode, "apply_to": "response", "tools": tools})
					g := newPostBlockGateway(t, setup)
					_, body := g.do(t, "/v1/chat/completions", answerChatBody(true))
					if strings.Contains(body, `"arguments"`) {
						t.Errorf("the client got the call: %s", body)
					}
					assertStreamEndsWithGuardrailError(t, body, "answer_unavailable")
				})
			}
		}
	}
}

// Some providers send a call's name again in each chunk of it.
func TestAnswerCheck_ANameRepeatedInEachChunkIsRead(t *testing.T) {
	tool := func(id, name, args string) string { return toolChunk(id+`"type":"function",`, name, args) }
	const id = `"id":"c1",`
	for name, chunks := range map[string][]string{
		"tool_calls, with the id":            {tool(id, "delete_all", ""), tool(id, "delete_all", "{}")},
		"tool_calls, with the id only":       {tool(id, "delete_all", ""), tool(id, "delete_all", ""), tool("", "", "{}")},
		"tool_calls, with the arguments":     {tool(id, "delete_all", "{"), tool("", "delete_all", "}")},
		"tool_calls, after the arguments":    {tool(id, "delete_all", "{"), tool("", "delete_all", ""), tool("", "", "}")},
		"tool_calls, the id once":            {tool(id, "delete_all", ""), tool("", "delete_all", "{"), tool("", "delete_all", "}")},
		"function_call":                      {functionChunk("delete_all", "{"), functionChunk("delete_all", "}")},
		"function_call, no arguments yet":    {functionChunk("delete_all", ""), functionChunk("delete_all", "{}")},
		"function_call, after its two parts": {functionChunk("delete", ""), functionChunk("_all", ""), functionChunk("delete_all", "{}")},
		"a name in two parts":                {tool(id, "delete", ""), tool("", "_all", ""), tool("", "", "{}")},
	} {
		t.Run(name, func(t *testing.T) {
			g := newPostBlockGateway(t, answerToolRule(chunksUpstream(chunks...)))
			_, body := g.do(t, "/v1/chat/completions", answerChatBody(true))
			assertStreamEndsWithGuardrailError(t, body, "content_blocked")
			assertBlockLogged(t, g.entry(t), toolPermissions)
		})
	}
}

// Two equal parts of a name, sent before the arguments, are two parts.
func TestStreamCapture_JoinsEqualPartsOfAName(t *testing.T) {
	c := newStreamCapture(true)
	for i, part := range []string{"go", "go"} {
		d := models.ToolCallDelta{Function: &models.FunctionCallDelta{Name: part}}
		if i == 0 {
			d.ID, d.Type = "c1", "function"
		}
		c.observe(models.StreamChunk{Choices: []models.StreamChoice{{Delta: models.Delta{ToolCalls: []models.ToolCallDelta{d}}}}})
	}
	if got := c.choices[0].tools[0].name.String(); got != "gogo" {
		t.Errorf("the name is %q, want gogo", got)
	}
}

func TestAnswerCheck_ACallWithoutANameIsWithheld(t *testing.T) {
	for name, message := range map[string]string{
		"tool_calls":    `"tool_calls":[{"id":"c1","type":"function","function":{"arguments":"{}"}}]`,
		"a blank name":  `"tool_calls":[{"id":"c1","type":"function","function":{"name":" ","arguments":"{}"}}]`,
		"function_call": `"function_call":{"arguments":"{}"}`,
	} {
		t.Run(name, func(t *testing.T) {
			g := newPostBlockGateway(t, answerToolRule(callingUpstream(message, message, "tool_calls")))
			code, body := g.do(t, "/v1/chat/completions", answerChatBody(false))
			if code != http.StatusForbidden || strings.Contains(body, `"arguments"`) || !strings.Contains(body, "content_blocked") {
				t.Errorf("status %d, body %s; want the guardrail's 403", code, body)
			}
			assertBlockLogged(t, g.entry(t), toolPermissions)
		})
	}
}
