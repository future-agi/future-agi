package server

import (
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/mcpsec"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/secrets"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/plugins/cache"
	"github.com/futureagi/agentcc-gateway/internal/tokenizer"
)

// A call of a custom tool (OpenAI's tools that take free text) is a call as any
// other: it reaches the client whole, and every check, the log and the token count
// read its name and its input.

// customCall is a call of the custom tool name, whole and in the parts of a stream.
func customCall(name, input string) (message, delta string) {
	in, _ := json.Marshal(input)
	call := fmt.Sprintf(`"id":"c1","type":"custom","custom":{"name":%q,"input":%s}`, name, in)
	return `"tool_calls":[{` + call + `}]`, `"tool_calls":[{"index":0,` + call + `}]`
}

func customUpstream(name, input string) http.HandlerFunc {
	message, delta := customCall(name, input)
	return callingUpstream(message, delta, "tool_calls")
}

const codeInput = "print(\"<a> & b\")\nprint(12345678901234567890)\n"

func TestACustomCallReachesTheClientAndTheLogWhole(t *testing.T) {
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("stream %t", stream), func(t *testing.T) {
			setup := answerToolRule(customUpstream("run_code", codeInput))
			setup.capture = true
			g := newPostBlockGateway(t, setup)
			code, body := g.do(t, "/v1/chat/completions", answerChatBody(stream))
			message, delta := customCall("run_code", codeInput)
			want := message
			if stream {
				want = delta
			}
			if code != http.StatusOK || !strings.Contains(decodedStream(t, body), decodedJSON(t, "{"+want+"}")[1:len(decodedJSON(t, "{"+want+"}"))-1]) {
				t.Errorf("status %d, body %s; want %s", code, body, want)
			}
			if strings.Contains(body, `"function"`) {
				t.Errorf("the custom call has a function: %s", body)
			}
			logged, _ := json.Marshal(g.entry(t)["response_body"])
			if !strings.Contains(string(logged), `\"custom\"`) && !strings.Contains(string(logged), `"custom":{"input"`) && !strings.Contains(string(logged), `"custom":{"name"`) ||
				!strings.Contains(string(logged), "12345678901234567890") {
				t.Errorf("the log has %s, want the call", logged)
			}
		})
	}
}

// decodedStream is each event of an SSE body, or the body itself, as decodedJSON.
func decodedStream(t *testing.T, body string) string {
	t.Helper()
	var out strings.Builder
	for line := range strings.Lines(body) {
		out.WriteString(decodedJSON(t, strings.TrimSpace(strings.TrimPrefix(line, "data: "))))
	}
	return out.String()
}

// The rules for an answer: the tool's name, and what stands in the input.
func TestAnswerCheck_ACustomCallIsRead(t *testing.T) {
	const secret = "AKIA" + "QYLPMN5HFIQR7BBC"
	for name, tc := range map[string]struct {
		check guardrails.Guardrail
		setup func(http.HandlerFunc) postBlockSetup
		tool  string
		input string
	}{
		"the tool permissions, by the name": {setup: answerToolRule, tool: legacyForbidden, input: "x"},
		"the secret detection, by the input": {check: secrets.New(nil), tool: "run_code",
			input: "client(\"" + secret + "\")"},
		"the tool security, by the input": {check: mcpsec.New("mcp-security", map[string]any{"validate_outputs": true}), tool: "run_code",
			input: "run '; DROP " + "TABLE users; --"},
	} {
		for _, stream := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/stream %t", name, stream), func(t *testing.T) {
				upstream := customUpstream(tc.tool, tc.input)
				setup := postBlockSetup{upstream: upstream}
				rule := toolPermissions
				if tc.setup != nil {
					setup = tc.setup(upstream)
				} else {
					rule = tc.check.Name()
					setup.staticRule, setup.checks = rule, map[string]guardrails.Guardrail{rule: tc.check}
				}
				g := newPostBlockGateway(t, setup)
				code, body := g.do(t, "/v1/chat/completions", answerChatBody(stream))
				if strings.Contains(body, `"input"`) || !strings.Contains(body, "content_blocked") {
					t.Errorf("status %d, body %s; want the call withheld", code, body)
				}
				assertBlockLogged(t, g.entry(t), rule)
			})
		}
	}
}

// An answer of /v1/responses has a custom call as an item of its own.
func TestAnswerCheck_ACustomCallOfTheResponsesAPIIsRead(t *testing.T) {
	for name, item := range map[string]string{
		"a function's call": `{"type":"function_call","id":"i1","call_id":"c1","status":"completed","name":%q,"arguments":"{}"}`,
		"a custom call":     `{"type":"custom_tool_call","id":"i1","call_id":"c1","status":"completed","name":%q,"input":"rows()"}`,
	} {
		for _, tool := range []string{"lookup", legacyForbidden} {
			t.Run(name+"/"+tool, func(t *testing.T) {
				g := newPostBlockGateway(t, answerToolRule(func(w http.ResponseWriter, r *http.Request) {
					if r.Method == http.MethodPost {
						w.Header().Set("Content-Type", "application/json")
						fmt.Fprintf(w, `{"id":"resp_1","object":"response","created_at":1760000000,"status":"completed","model":"gpt-4o","output":[`+item+`],"usage":{"input_tokens":5,"output_tokens":9,"total_tokens":14}}`, tool)
					}
				}))
				code, body := g.do(t, "/v1/responses", `{"model":"gpt-4o","input":"hello"}`)
				if served := strings.Contains(body, `"call_id"`); served != (tool == "lookup") {
					t.Errorf("status %d, the client got the call: %v; body %s", code, served, body)
				}
			})
		}
	}
}

// Parts of two forms at one index are not one call that a check could read.
func TestAnswerCheck_ACallInTwoFormsIsRefused(t *testing.T) {
	const custom = `{"index":0,"delta":{"tool_calls":[{"index":0,%s"custom":{"name":%q,"input":"x"}}]}}`
	for name, chunks := range map[string][]string{
		"a function, then a custom part":          {toolChunk(`"id":"c1","type":"function",`, "lookup", "{}"), fmt.Sprintf(custom, "", "delete_all")},
		"a custom call, then a function":          {fmt.Sprintf(custom, `"id":"c1","type":"custom",`, "lookup"), toolChunk("", "delete_all", "{}")},
		"no type, a function, then a custom part": {toolChunk(`"id":"c1",`, "lookup", "{}"), fmt.Sprintf(custom, "", "")},
		"no type, a custom call, then a function": {fmt.Sprintf(custom, `"id":"c1",`, "lookup"), toolChunk("", "", "{}")},
		"a function's type, custom parts":         {fmt.Sprintf(custom, `"id":"c1",`, "lookup"), fmt.Sprintf(custom, `"type":"function",`, "")},
	} {
		t.Run(name, func(t *testing.T) {
			g := newPostBlockGateway(t, answerToolRule(chunksUpstream(chunks...)))
			_, body := g.do(t, "/v1/chat/completions", answerChatBody(true))
			if strings.Contains(body, "lookup") || strings.Contains(body, "delete_all") {
				t.Errorf("the client got the call: %s", body)
			}
			assertStreamEndsWithGuardrailError(t, body, "answer_unavailable")
		})
	}
}

func customHistory(input string) string {
	call, _ := customCall("run_code", input)
	return `{"model":"gpt-4o","tools":[{"type":"custom","custom":{"name":"run_code"}}],"messages":[{"role":"user","content":"Look my record up."},` +
		`{"role":"assistant","content":null,` + call + `},` +
		`{"role":"tool","tool_call_id":"c1","content":"found"}]}`
}

// The checks on a request read a custom call of its history, and what they rewrite
// goes to the provider and to the log.
func TestRequestCheck_ACustomCallOfTheHistoryIsRead(t *testing.T) {
	const input = "find(ssn=\"" + requestCheckSSN + "\")\n"
	for _, shape := range requestCheckShapes {
		t.Run("a match is refused / "+shape.name, func(t *testing.T) {
			g, calls := newRequestCheckGateway(t, shape.setup)
			code, body := g.do(t, "/v1/chat/completions", customHistory(input))
			assertRequestRefused(t, g, calls, openaiWire, code, body, requestCheck)
		})
		t.Run("no match is sent whole / "+shape.name, func(t *testing.T) {
			g, calls := newRequestCheckGateway(t, shape.setup)
			code, body := g.do(t, "/v1/chat/completions", customHistory("find(7)\n"))
			if code != http.StatusOK || calls.count() != 1 || !strings.Contains(calls.bodies[0], `{"id":"c1","type":"custom","custom":{"name":"run_code","input":"find(7)\n"}}`) {
				t.Errorf("status %d, body %s, the provider got %v; want the call as sent", code, body, calls.bodies)
			}
		})
	}
	for _, shape := range remediationShapes("mask") {
		t.Run("a rewrite reaches the provider and the log / "+shape.name, func(t *testing.T) {
			setup := shape.setup
			setup.capture = true
			g, calls := newRequestCheckGateway(t, setup)
			code, resp := g.do(t, "/v1/chat/completions", customHistory(input))
			const masked = `"input":"find(ssn=\"***\")\n"`
			if sent := assertRewriteSent(t, calls, code, resp, "***", 1); !strings.Contains(sent, masked) {
				t.Errorf("the provider got %s, want the input masked in place", sent)
			}
			logged, _ := json.Marshal(g.entry(t)["request_body"])
			if strings.Contains(string(logged), requestCheckSSN) || !strings.Contains(string(logged), "***") {
				t.Errorf("the log keeps %s, want the input masked", logged)
			}
		})
	}
}

// The rules on tools know a custom tool by its own name, in OpenAI's form and in
// Anthropic's.
func TestRequestCheck_CustomToolsAreHeldToTheToolRules(t *testing.T) {
	for tools, allowed := range map[string]bool{
		`[{"type":"custom","custom":{"name":"lookup"}}]`:                                  true,
		`[{"type":"custom","custom":{"name":"delete_all"}}]`:                              false,
		`[{"type":"custom","name":"delete_all","input_schema":{"type":"object"}}]`:        false,
		`[{"type":"custom","custom":{"name":"lookup"},"name":"delete_all"}]`:              false,
		`[{"type":"custom","custom":{"name":"delete_all"},"function":{"name":"lookup"}}]`: false,
		`[{"type":"custom","custom":{"name":"delete_all"},"Function":{"name":"lookup"}}]`: false,
		`[{"type":"custom","Custom":{"name":"lookup"},"custom":{"name":"delete_all"}}]`:   false,
	} {
		for _, mode := range []string{"allowlist", "denylist"} {
			for _, stream := range []string{"false", "true"} {
				setup := toolPermissionsSetup()
				if setup.orgChecks[toolPermissions].Config["mode"] = mode; mode == "denylist" {
					setup.orgChecks[toolPermissions].Config["tools"] = "delete_all"
				}
				g, calls := newRequestCheckGateway(t, setup)
				code, body := g.do(t, "/v1/chat/completions", `{"model":"gpt-4o","stream":`+stream+`,"messages":[{"role":"user","content":"hi"}],"tools":`+tools+`}`)
				if !allowed {
					assertRequestRefused(t, g, calls, openaiWire, code, body, toolPermissions)
				} else if code != http.StatusOK || calls.count() != 1 || !strings.Contains(calls.bodies[0], tools) {
					t.Errorf("%s, stream %s, %s: status %d, body %s, sent %v; want the tool sent as it is", mode, stream, tools, code, body, calls.bodies)
				}
			}
		}
	}
}

// An estimate counts the input, and two requests that differ in it do not share an
// answer in the cache.
func TestTheInputOfACustomCallCounts(t *testing.T) {
	message := func(input string) models.Message {
		var m models.Message
		if err := json.Unmarshal([]byte(`{"role":"assistant","tool_calls":[{"id":"c1","type":"custom","custom":{"name":"run_code","input":"`+input+`"}}]}`), &m); err != nil {
			t.Fatal(err)
		}
		return m
	}
	short, long := message("x"), message(strings.Repeat("abcd", 100))
	if more := tokenizer.EstimateTokens([]models.Message{long}) - tokenizer.EstimateTokens([]models.Message{short}); more < 90 {
		t.Errorf("400 characters of input count %d tokens more in a request", more)
	}
	req := func(m models.Message) *models.ChatCompletionRequest {
		return &models.ChatCompletionRequest{Model: "gpt-4o", Messages: []models.Message{m}}
	}
	answer := func(m models.Message) *models.ChatCompletionResponse {
		return &models.ChatCompletionResponse{Choices: []models.Choice{{Message: m}}}
	}
	if usage := billing.EstimateResponseUsage(req(short), answer(long)); usage == nil || usage.CompletionTokens < 100 {
		t.Errorf("400 characters of input are the usage %+v of an answer", usage)
	}
	if cache.BuildCacheKey("org", "", req(short)) == cache.BuildCacheKey("org", "", req(long)) {
		t.Error("two requests with another input have one cache key")
	}
}

func TestACustomCallIsOutputInAStream(t *testing.T) {
	part := models.StreamChunk{Choices: []models.StreamChoice{{}}}
	if err := json.Unmarshal([]byte(`{"tool_calls":[{"index":0,"custom":{"input":"print(1)"}}]}`), &part.Choices[0].Delta); err != nil {
		t.Fatal(err)
	}
	var output streamedOutput
	output.observe(part)
	if !chunkCarriesOutput(part) || output.chars != len("print(1)") {
		t.Errorf("counted %d characters of output, want the input", output.chars)
	}
}

// An empty answer to a request that carries an added schema is asked for once more, one
// with a custom call is not.
func TestAnAnswerWithACustomCallSaysSomething(t *testing.T) {
	message, _ := customCall("run_code", codeInput)
	for body, nothing := range map[string]bool{`{"role":"assistant","content":null,` + message + `}`: false, `{"role":"assistant","content":null}`: true} {
		var answer models.ChatCompletionResponse
		if err := json.Unmarshal([]byte(`{"choices":[{"index":0,"message":`+body+`}]}`), &answer); err != nil {
			t.Fatal(err)
		}
		if got := saysNothing(&answer); got != nothing {
			t.Errorf("%s: says nothing = %v, want %v", body, got, nothing)
		}
	}
}

// A provider without custom tools is passed over while another model or target is left. The
// caller reads that refusal only when there is none, and an outage as an outage.
func TestAProviderWithoutCustomToolsEndsNoChain(t *testing.T) {
	const (
		tool = `,"tools":[{"type":"custom","custom":{"name":"run_code"}}]`
		call = `{"role":"assistant","content":null,"tool_calls":[{"id":"c1","type":"custom","custom":{"name":"run_code","input":"1"}}]},{"role":"tool","tool_call_id":"c1","content":"1"},`
	)
	for name, tc := range map[string]struct {
		chain       []string
		history     string // or the choice, behind the tools
		status      int
		says        string
		down, serve int // calls of the model that is down, and of the one that serves
	}{
		"after an outage, and another is left":    {[]string{"down", "claude", "serves"}, "", http.StatusOK, "ok", 1, 1},
		"after an outage, and it is the last":     {[]string{"down", "claude"}, "", http.StatusBadGateway, "is down", 1, 0},
		"it is the first":                         {[]string{"claude", "serves"}, "", http.StatusOK, "ok", 0, 1},
		"it is the first, and no failover is set": {[]string{"claude", "serves"}, "", http.StatusOK, "ok", 0, 1},
		"it is the first, then an outage":         {[]string{"claude", "down"}, "", http.StatusBadGateway, "is down", 1, 0},
		"it is alone":                             {[]string{"claude"}, "", http.StatusBadRequest, "claude has no custom tools", 0, 0},
		"neither has them":                        {[]string{"claude", "gemini"}, "", http.StatusBadRequest, "claude has no custom tools", 0, 0},
		"a call in the history, for Gemini":       {[]string{"down", "gemini", "serves"}, call, http.StatusOK, "ok", 1, 1},
		"two without them, and another is left":   {[]string{"gemini", "claude", "serves"}, call, http.StatusOK, "ok", 0, 1},
		"a tool is required":                      {[]string{"cohere", "gemini", "claude", "serves"}, `,"tool_choice":"required"`, http.StatusOK, "ok", 0, 1},
		"the choice names the tool":               {[]string{"cohere", "serves"}, `,"tool_choice":{"type":"custom","custom":{"name":"run_code"}}`, http.StatusOK, "ok", 0, 1},
		"a tool is required, and it is alone":     {[]string{"cohere"}, `,"tool_choice":"required"`, http.StatusBadRequest, "cohere has no custom tools", 0, 0},
	} {
		for _, stream := range []bool{false, true} {
			for _, targets := range []bool{false, true} { // the chain is of targets of one model
				if targets && strings.Contains(name, "no failover") {
					continue // targets are left by a failover only
				}
				t.Run(fmt.Sprintf("%s/stream=%t/targets=%t", name, stream, targets), func(t *testing.T) {
					var down, served, never atomic.Int32
					stand := func(calls *atomic.Int32, answer http.HandlerFunc) string {
						upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
							if r.Method == http.MethodPost {
								calls.Add(1)
							}
							answer(w, r)
						}))
						t.Cleanup(upstream.Close)
						return upstream.URL
					}
					outage := stand(&down, func(w http.ResponseWriter, _ *http.Request) {
						w.WriteHeader(http.StatusServiceUnavailable)
						_, _ = io.WriteString(w, `{"error":{"message":"the model is down"}}`)
					})
					serves := stand(&served, func(w http.ResponseWriter, _ *http.Request) {
						if stream {
							w.Header().Set("Content-Type", "text/event-stream")
							_, _ = io.WriteString(w, chatStream)
							return
						}
						_, _ = io.WriteString(w, chatAnswer)
					})
					without := stand(&never, func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusBadRequest) })

					cfg := config.DefaultConfig()
					entries := map[string]config.ProviderConfig{
						"down":   {BaseURL: outage, APIFormat: "openai"},
						"serves": {BaseURL: serves, APIFormat: "openai"},
						"claude": {BaseURL: without, APIFormat: "anthropic"},
						"gemini": {BaseURL: without, APIFormat: "gemini"},
						"cohere": {BaseURL: without, APIFormat: "cohere"},
					}
					cfg.Providers = map[string]config.ProviderConfig{}
					if !strings.Contains(name, "no failover") {
						cfg.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: 4, OnStatusCodes: []int{502, 503}}
					}
					cfg.Routing.DefaultStrategy = "round-robin"
					var chain []string
					var order []config.RoutingTargetConfig
					for i, id := range tc.chain {
						entry := entries[id]
						if entry.APIKey, entry.Models = "k", []string{"model-" + id}; targets {
							entry.Models = []string{"m"}
						}
						cfg.Providers[id] = entry
						chain = append(chain, "model-"+id)
						order = append(order, config.RoutingTargetConfig{Provider: id, Weight: 1, Priority: i + 1})
					}
					model := "m"
					if targets {
						cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{"m": order}
					} else {
						model = chain[0]
						cfg.Routing.ModelFallbacks = map[string][]string{model: chain[1:]}
					}
					history, choice := tc.history, ""
					if strings.HasPrefix(history, ",") {
						history, choice = "", tc.history
					}
					_, gateway := adaptiveServer(t, cfg)
					resp, err := gateway.Client().Post(gateway.URL+"/v1/chat/completions", "application/json",
						strings.NewReader(fmt.Sprintf(`{"model":%q,"stream":%t,"messages":[%s{"role":"user","content":"go"}]%s%s}`, model, stream, history, tool, choice)))
					if err != nil {
						t.Fatal(err)
					}
					defer resp.Body.Close()
					body, _ := io.ReadAll(resp.Body)
					if resp.StatusCode != tc.status || !strings.Contains(string(body), tc.says) {
						t.Errorf("status %d: %s; want %d with %q", resp.StatusCode, body, tc.status, tc.says)
					}
					if int(down.Load()) != tc.down || int(served.Load()) != tc.serve || never.Load() != 0 {
						t.Errorf("%d calls of the one that is down, %d of the one that serves, %d of those without custom tools", down.Load(), served.Load(), never.Load())
					}
				})
			}
		}
	}
}

// An agent keeps one list of tools and allows a function alone for a turn. Claude gets that
// function, first in a chain or after an outage.
func TestClaudeGetsTheFunctionThatIsAllowedBesideACustomTool(t *testing.T) {
	const tools = `"tools":[{"type":"custom","custom":{"name":"run_code"}},{"type":"function","function":{"name":"lookup"}}],"tool_choice":{"type":"allowed_tools","allowed_tools":{"mode":"required","tools":[{"type":"function","function":{"name":"lookup"}}]}}`
	for _, chain := range [][]string{{"claude"}, {"down", "claude"}} {
		for _, stream := range []bool{false, true} {
			t.Run(fmt.Sprintf("%v/stream=%t", chain, stream), func(t *testing.T) {
				var sent atomic.Value
				down := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(http.StatusServiceUnavailable) }))
				t.Cleanup(down.Close)
				claude := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					if r.Method != http.MethodPost {
						return
					}
					body, _ := io.ReadAll(r.Body)
					sent.Store(string(body))
					if stream {
						w.Header().Set("Content-Type", "text/event-stream")
						_, _ = io.WriteString(w, claudeStream)
						return
					}
					_, _ = io.WriteString(w, `{"id":"m","type":"message","role":"assistant","model":"m","content":[{"type":"text","text":"ok"}],"stop_reason":"end_turn","usage":{"input_tokens":1,"output_tokens":1}}`)
				}))
				t.Cleanup(claude.Close)
				cfg := config.DefaultConfig()
				cfg.Providers = map[string]config.ProviderConfig{
					"down":   {BaseURL: down.URL, APIKey: "k", APIFormat: "openai", Models: []string{"model-down"}},
					"claude": {BaseURL: claude.URL, APIKey: "k", APIFormat: "anthropic", Models: []string{"model-claude"}},
				}
				cfg.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: 2, OnStatusCodes: []int{502, 503}}
				cfg.Routing.DefaultStrategy = "round-robin"
				if len(chain) > 1 {
					cfg.Routing.ModelFallbacks = map[string][]string{"model-down": {"model-claude"}}
				}
				_, gateway := adaptiveServer(t, cfg)
				resp, err := gateway.Client().Post(gateway.URL+"/v1/chat/completions", "application/json",
					strings.NewReader(fmt.Sprintf(`{"model":"model-%s","stream":%t,"messages":[{"role":"user","content":"go"}],%s}`, chain[0], stream, tools)))
				if err != nil {
					t.Fatal(err)
				}
				defer resp.Body.Close()
				body, _ := io.ReadAll(resp.Body)
				got, _ := sent.Load().(string)
				if resp.StatusCode != http.StatusOK || !strings.Contains(string(body), "ok") || !strings.Contains(got, `"name":"lookup"`) || strings.Contains(got, "run_code") {
					t.Errorf("status %d: %s; Claude got %s", resp.StatusCode, body, got)
				}
			})
		}
	}
}

// A target that is passed over takes none of the run's attempts, and the log has it as
// skipped.
func TestATargetWithoutCustomToolsIsNoAttempt(t *testing.T) {
	for _, stream := range []bool{false, true} {
		var asked atomic.Int32
		down := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			if r.Method == http.MethodPost {
				asked.Add(1)
			}
			w.WriteHeader(http.StatusServiceUnavailable)
		}))
		t.Cleanup(down.Close)
		serves := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			if stream {
				w.Header().Set("Content-Type", "text/event-stream")
				_, _ = io.WriteString(w, chatStream)
				return
			}
			_, _ = io.WriteString(w, chatAnswer)
		}))
		t.Cleanup(serves.Close)
		cfg := config.DefaultConfig()
		cfg.Providers = map[string]config.ProviderConfig{
			"a-claude": {BaseURL: down.URL, APIKey: "k", APIFormat: "anthropic", Models: []string{"m"}},
			"b-claude": {BaseURL: down.URL, APIKey: "k", APIFormat: "anthropic", Models: []string{"m"}},
			"c-down":   {BaseURL: down.URL, APIKey: "k", APIFormat: "openai", Models: []string{"m"}},
			"d-serves": {BaseURL: serves.URL, APIKey: "k", APIFormat: "openai", Models: []string{"m"}},
		}
		cfg.Routing.DefaultStrategy = "round-robin"
		cfg.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: 2, OnStatusCodes: []int{502, 503}}
		cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{"m": {{Provider: "a-claude"}, {Provider: "b-claude"}, {Provider: "c-down"}, {Provider: "d-serves"}}}
		_, gateway := adaptiveServer(t, cfg)
		for range 4 { // each of them is the first once
			resp, err := gateway.Client().Post(gateway.URL+"/v1/chat/completions", "application/json",
				strings.NewReader(fmt.Sprintf(`{"model":"m","stream":%t,"messages":[{"role":"user","content":"go"}],"tools":[{"type":"custom","custom":{"name":"run_code"}}]}`, stream)))
			if err != nil {
				t.Fatal(err)
			}
			body, _ := io.ReadAll(resp.Body)
			resp.Body.Close()
			if resp.StatusCode != http.StatusOK {
				t.Errorf("stream %t: status %d: %s", stream, resp.StatusCode, body)
			}
		}
		if asked.Load() > 4 {
			t.Errorf("stream %t: %d calls of targets that serve nothing", stream, asked.Load())
		}
	}
}

// A provider that answers a Messages client with a custom call that nobody offered: the
// answer cannot carry it, and that is the provider's fault.
func TestAMessagesClientGetsNoCustomCall(t *testing.T) {
	message, delta := customCall("run_code", codeInput)
	for _, stream := range []bool{false, true} {
		upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
			if stream {
				w.Header().Set("Content-Type", "text/event-stream")
				_, _ = io.WriteString(w, `data: {"id":"c","object":"chat.completion.chunk","model":"m","choices":[{"index":0,"delta":{"role":"assistant",`+delta+`}}]}`+"\n\n"+`data: {"id":"c","object":"chat.completion.chunk","model":"m","choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}`+"\n\ndata: [DONE]\n\n")
				return
			}
			_, _ = io.WriteString(w, `{"id":"c","object":"chat.completion","model":"m","choices":[{"index":0,"message":{"role":"assistant","content":null,`+message+`},"finish_reason":"tool_calls"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2}}`)
		}))
		t.Cleanup(upstream.Close)
		cfg := config.DefaultConfig()
		cfg.Providers = map[string]config.ProviderConfig{"own": {BaseURL: upstream.URL, APIKey: "k", APIFormat: "openai", Models: []string{"m"}}}
		_, gateway := adaptiveServer(t, cfg)
		resp, err := gateway.Client().Post(gateway.URL+"/v1/messages", "application/json",
			strings.NewReader(fmt.Sprintf(`{"model":"m","max_tokens":20,"stream":%t,"messages":[{"role":"user","content":"go"}],"tools":[{"name":"lookup","input_schema":{"type":"object"}}]}`, stream)))
		if err != nil {
			t.Fatal(err)
		}
		body, _ := io.ReadAll(resp.Body)
		resp.Body.Close()
		if strings.Contains(string(body), "print(") || strings.Contains(string(body), "failed to format") || !stream && (resp.StatusCode != http.StatusBadGateway || !strings.Contains(string(body), "which the Messages API cannot carry")) || stream && !strings.Contains(string(body), "event: error") {
			t.Errorf("stream %t: status %d: %s", stream, resp.StatusCode, body)
		}
	}
}

// The same for an answer that the gateway has already, such as one from the cache.
func TestAStoredCustomCallIsNoMessagesAnswer(t *testing.T) {
	message, _ := customCall("run_code", codeInput)
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Response = &models.ChatCompletionResponse{}
	if err := json.Unmarshal([]byte(`{"id":"c","model":"m","choices":[{"index":0,"message":{"role":"assistant","content":null,`+message+`},"finish_reason":"tool_calls"}]}`), rc.Response); err != nil {
		t.Fatal(err)
	}
	w := httptest.NewRecorder()
	(&Handlers{}).writeAnthropicShortCircuit(w, rc)
	if w.Code != http.StatusBadGateway || !strings.Contains(w.Body.String(), "which the Messages API cannot carry") {
		t.Errorf("status %d: %s", w.Code, w.Body)
	}
}
