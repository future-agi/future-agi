package server

import (
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"sync"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/plugins/agentbudget"
	"github.com/futureagi/agentcc-gateway/internal/providers/openai"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// A chat call with function tools goes to OpenAI's Responses API for some models. Its
// maximum holds there too.

// onResponses are the models here that take function tools only there, with what
// the caller sends beside the tool.
var onResponses = []struct{ model, extra string }{{"gpt-6.1-sol", ""}, {"gpt-5.4", `"reasoning_effort":"low",`}}

// onChat takes function tools on chat completions.
const onChat = "gpt-4.1"

// openAIPrice is dollars per million tokens: a prompt that is written to the cache,
// and the output.
var openAIPrice = map[string][2]float64{"gpt-6.1-sol": {2.5, 10}, "gpt-6-sol": {2.5, 10}, "gpt-5.4": {2.5, 15}, onChat: {2, 8}}

// paysFor is a maximum in dollars for a short prompt with a tool, which counts as about
// 2,700 tokens, and output tokens on model.
func paysFor(model string, output int) float64 {
	price := openAIPrice[model]
	return (2_700*price[0] + float64(output)*price[1]) / 1e6
}

type openAICall struct {
	path string
	body map[string]any
}

// limit is the output limit on the wire, 0 for none.
func (c openAICall) limit() int {
	most := 0.0
	for _, field := range []string{"max_output_tokens", "max_completion_tokens", "max_tokens"} {
		n, _ := c.body[field].(float64)
		most = max(most, n)
	}
	return int(most)
}

// openAIEndpoints answers both of OpenAI's endpoints: the prompt has prompt tokens,
// all written to the cache, and the answer is as long as its limit.
type openAIEndpoints struct {
	prompt int
	drops  int // of the first calls, once their answer began
	mu     sync.Mutex
	sent   []openAICall
}

func (u *openAIEndpoints) calls() []openAICall {
	u.mu.Lock()
	defer u.mu.Unlock()
	return slices.Clone(u.sent)
}

func (u *openAIEndpoints) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	call := openAICall{path: r.URL.Path}
	if r.Method != http.MethodPost || json.NewDecoder(r.Body).Decode(&call.body) != nil {
		return // the model list
	}
	u.mu.Lock()
	u.sent = append(u.sent, call)
	n := len(u.sent)
	u.mu.Unlock()
	if n <= u.drops {
		w.Header().Set("Content-Length", "1000")
		_, _ = w.Write([]byte("{"))
		w.(http.Flusher).Flush() // the adapter does not repeat a call whose answer began
		panic(http.ErrAbortHandler)
	}
	w.Header().Set("Content-Type", "application/json")
	format, out := "%s", call.limit()
	stream := call.body["stream"] == true
	if stream {
		w.Header().Set("Content-Type", "text/event-stream")
	}
	details := fmt.Sprintf(`{"cached_tokens":0,"cache_write_tokens":%d}`, u.prompt)
	switch answer := ""; {
	case call.path == "/v1/responses":
		answer = fmt.Sprintf(`{"id":"r","object":"response","status":"completed","model":%q,"output":[{"type":"function_call","call_id":"c","name":"get_weather","arguments":"{}"}],"usage":{"input_tokens":%d,"input_tokens_details":%s,"output_tokens":%d,"total_tokens":%d}}`,
			call.body["model"], u.prompt, details, out, u.prompt+out)
		if stream {
			format = "data: {\"type\":\"response.completed\",\"response\":%s}\n\n"
		}
		_, _ = fmt.Fprintf(w, format, answer)
	default:
		object, message := "chat.completion", "message"
		if stream {
			object, message, format = "chat.completion.chunk", "delta", "data: %s\n\ndata: [DONE]\n\n"
		}
		answer = fmt.Sprintf(`{"id":"c","object":%q,"model":%q,"choices":[{"index":0,%q:{"role":"assistant","content":"ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":%d,"prompt_tokens_details":%s,"completion_tokens":%d,"total_tokens":%d}}`,
			object, call.body["model"], message, u.prompt, details, out, u.prompt+out)
		_, _ = fmt.Fprintf(w, format, answer)
	}
}

// responsesGateway is a gateway whose provider openai is OpenAI's own API, with up
// behind it. run says what a run spent, by the prices that are recorded.
func responsesGateway(t *testing.T, up *openAIEndpoints, o maxOptions) (*Server, func(run string) redisstate.AgentBudgetState) {
	t.Helper()
	o.cost = true
	srv, run := maxRunGateway(t, startBillingUpstream(t), o)
	tap := httptest.NewServer(up)
	t.Cleanup(tap.Close)
	p, err := openai.New("openai", bridgeProviderConfig(tap, false))
	if err != nil {
		t.Fatal(err)
	}
	srv.handlers.registry.RegisterProvider("openai", officialOpenAI{p}, []string{"gpt-6.1-sol", "gpt-6-sol", "gpt-6-sol-pro", "gpt-5.6-cyber", "gpt-5.4", onChat})
	return srv, run
}

// The checked limit is max_output_tokens on the wire, for a first attempt, a retry and
// a fallback between the two endpoints.
func TestTheCheckedLimitIsSentOverResponses(t *testing.T) {
	bothShapes(t, func(t *testing.T, stream bool) {
		for _, m := range onResponses {
			for _, tc := range []struct {
				name, limits string
				drops        int
				retries      int
				models       []string // the one that is asked for, and its fallback
				pays         []int    // the output of each attempt that the maximum pays for
				sent         []int    // the limits; -1 is a lowered one
			}{
				{"max_tokens", `"max_tokens":2000,`, 0, 0, []string{m.model}, []int{1000}, []int{-1}},
				{"max_completion_tokens", `"max_completion_tokens":2000,`, 0, 0, []string{m.model}, []int{1000}, []int{-1}},
				{"both", `"max_tokens":3000,"max_completion_tokens":2000,`, 0, 0, []string{m.model}, []int{1000}, []int{-1}},
				{"a limit that fits", `"max_tokens":2000,`, 0, 0, []string{m.model}, []int{4000}, []int{2000}},
				{"no limit", "", 0, 0, []string{m.model}, []int{1000}, []int{-1}},
				{"no limit, the default fits", "", 0, 0, []string{m.model}, []int{6000}, []int{4096}},
				{"a retry", `"max_tokens":1000,`, 1, 1, []string{m.model}, []int{1000, 400}, []int{1000, -1}},
				{"a fallback from chat", `"max_tokens":1000,`, 1, 0, []string{onChat, m.model}, []int{1000, 400}, []int{1000, -1}},
				{"a fallback to chat", `"max_tokens":1000,`, 1, 0, []string{m.model, onChat}, []int{1000, 400}, []int{1000, -1}},
			} {
				t.Run(m.model+"/"+tc.name, func(t *testing.T) {
					up := &openAIEndpoints{prompt: 75, drops: tc.drops}
					srv, run := responsesGateway(t, up, maxOptions{retries: tc.retries})
					extra := tc.limits + m.extra
					if len(tc.models) > 1 {
						extra += fmt.Sprintf(`"models":[%q],`, tc.models[1])
					}
					usd := 0.0
					for i, output := range tc.pays {
						usd += paysFor(tc.models[min(i, len(tc.models)-1)], output)
					}
					w := maxCall(srv, "/v1/chat/completions", chatToolBody(tc.models[0], stream, extra), maxCostHdr, usdHeader(usd), "x-agentcc-run-id", "r")
					calls := up.calls()
					if w.Code != http.StatusOK || len(calls) != len(tc.sent) {
						t.Fatalf("HTTP %d, sent %v, want %d calls: %s", w.Code, calls, len(tc.sent), w.Body)
					}
					for i, call := range calls {
						path, field := "/v1/responses", "max_output_tokens"
						if call.body["model"] == onChat {
							path, field = "/v1/chat/completions", "max_completion_tokens"
							if call.body[field] == nil {
								field = "max_tokens"
							}
						}
						limit, _ := call.body[field].(float64)
						if call.path != path || int(limit) != call.limit() {
							t.Errorf("call %d went to %s with %s %v, want %s: %v", i+1, call.path, field, call.body[field], path, call.body)
						}
						if want := tc.sent[i]; want > 0 && call.limit() != want {
							t.Errorf("call %d was sent with %d, want %d", i+1, call.limit(), want)
						} else if want < 0 {
							if named := w.Header().Get(agentbudget.HeaderMaxTokensClamped); call.limit() < 256 || fmt.Sprint(call.limit()) != named {
								t.Errorf("call %d was sent with %d, want the lowered limit %q", i+1, call.limit(), named)
							}
						}
					}
					if spent := run("r").SpentMicros; spent == 0 || float64(spent) > usd*1e6 {
						t.Errorf("charged %d micros with a maximum of $%g", spent, usd)
					}
				})
			}
		}
	})
}

// What costs more than the price per token is refused before the endpoint is chosen.
func TestADearerCallIsNotSentOverResponses(t *testing.T) {
	bothShapes(t, func(t *testing.T, stream bool) {
		for _, m := range onResponses {
			for name, change := range map[string]func(body string) string{
				"service_tier": func(body string) string {
					return strings.Replace(body, `"tools":`, `"service_tier":"priority","tools":`, 1)
				},
				"a search beside the function": func(body string) string {
					return strings.Replace(body, `"tools":[`, `"tools":[{"type":"web_search"},`, 1)
				},
			} {
				t.Run(m.model+"/"+name, func(t *testing.T) {
					up := &openAIEndpoints{prompt: 75}
					srv, _ := responsesGateway(t, up, maxOptions{})
					body := chatToolBody(m.model, stream, `"max_tokens":1000,`+m.extra)
					w := maxCall(srv, "/v1/chat/completions", change(body), maxCostHdr, "1")
					if w.Code != http.StatusPaymentRequired || len(up.calls()) != 0 {
						t.Errorf("HTTP %d, sent %v, want a 402 and nothing sent: %s", w.Code, up.calls(), w.Body)
					}
					if w := maxCall(srv, "/v1/chat/completions", body, maxCostHdr, "1"); w.Code != http.StatusOK || len(up.calls()) != 1 {
						t.Errorf("without it: HTTP %d, sent %v: %s", w.Code, up.calls(), w.Body)
					}
				})
			}
		}
	})
}

// A prompt that is written to the cache costs more than the input price. A maximum
// counts it at that price.
func TestCacheWritesOverResponsesStayUnderTheMaximum(t *testing.T) {
	var text string
	for _, p := range densePrompts() {
		if p.name == "hex words" {
			text = strings.Repeat(p.text+" ", 40) // 0.88 tokens for a byte
		}
	}
	const between = 2.2 // dollars per million tokens: the input price is 2, a write 2.5
	size := float64(len(text))
	bothShapes(t, func(t *testing.T, stream bool) {
		for _, model := range []string{"gpt-6-sol", "gpt-6.1-sol"} {
			for _, tc := range []struct {
				name   string
				usd    float64
				status int
			}{
				{"room for a part of the answer", size*openAIPrice["gpt-6-sol"][0]/1e6 + paysFor("gpt-6-sol", 1000), http.StatusOK},
				{"fits at the input price only", size*between/1e6 + 0.02, http.StatusPaymentRequired},
			} {
				t.Run(model+"/"+tc.name, func(t *testing.T) {
					up := &openAIEndpoints{prompt: int(size * 0.88)}
					srv, run := responsesGateway(t, up, maxOptions{})
					body := strings.Replace(chatToolBody(model, stream, `"max_tokens":2000,`), "Weather in Paris?", text, 1)
					w := maxCall(srv, "/v1/chat/completions", body, maxCostHdr, usdHeader(tc.usd), "x-agentcc-run-id", "r")
					calls := up.calls()
					if w.Code != tc.status {
						t.Fatalf("HTTP %d, want %d: %s", w.Code, tc.status, w.Body)
					}
					if tc.status != http.StatusOK {
						if len(calls) != 0 {
							t.Errorf("sent %d calls", len(calls))
						}
						return
					}
					least := float64(up.prompt)*openAIPrice[model][0] + float64(calls[0].limit())*openAIPrice[model][1]
					if spent := float64(run("r").SpentMicros); calls[0].path != "/v1/responses" || calls[0].limit() >= 2000 || spent < least-1 || spent > tc.usd*1e6 {
						t.Errorf("%s with a limit of %d, charged %g micros, want at least %g and at most $%g", calls[0].path, calls[0].limit(), spent, least, tc.usd)
					}
				})
			}
		}
	})
}

// OpenAI keeps a write for 12 hours at 2.5 times the input price, also of a model that is
// listed without that price. A maximum counts it, and not the 30-minute price.
func TestAWriteForHalfADayCountsInTheMaximum(t *testing.T) {
	var hex string
	for _, p := range densePrompts() {
		if p.name == "hex words" {
			hex = p.text + " " // 0.88 tokens for a byte
		}
	}
	for _, m := range []struct {
		name, model string
		repeat      int
		in, out     float64 // dollars per million tokens
		org         bool    // these are the organization's prices
	}{
		{"listed", "gpt-6-sol", 40, 2, 10, false},
		{"listed, a long prompt", "gpt-6-sol", 160, 4, 15, false},
		{"the organization's price", "gpt-6-sol", 40, 3, 12, true},
		{"the organization's price, no 12-hour price", "gpt-6-sol-pro", 40, 3, 12, true},
		{"no 12-hour price", "gpt-6-sol-pro", 40, 2, 10, false},
		{"no 12-hour price for a long prompt", "gpt-5.6-cyber", 160, 25, 112.5, false},
	} {
		text := strings.Repeat(hex, m.repeat)
		tokens := int(float64(len(text)) * 0.88)
		for name, ask := range map[string]func(body string) string{
			"the request": func(body string) string {
				return strings.Replace(body, `"tools":`, `"prompt_cache_options":{"ttl":"12h"},"tools":`, 1)
			},
			"a part": func(body string) string {
				return strings.Replace(body, `"content":"`+text+`"`, `"content":[{"type":"text","text":"`+text+`","prompt_cache_breakpoint":{"mode":"explicit","ttl":"12h"}}]`, 1)
			},
			"an escape": func(body string) string {
				return strings.Replace(body, `"tools":`, `"prompt_cache_options":{"ttl":"\u0031\u0032h"},"tools":`, 1)
			},
		} {
			t.Run(m.name+"/"+name, func(t *testing.T) {
				bothShapes(t, func(t *testing.T, stream bool) {
					up, org := &openAIEndpoints{prompt: tokens}, &tenant.OrgConfig{}
					if m.org {
						org.CostTracking = &tenant.CostTrackingConfig{Enabled: true, CustomPricing: map[string]*tenant.CustomPricing{m.model: {InputPerMTok: m.in, OutputPerMTok: m.out}}}
					}
					srv, _ := responsesGateway(t, up, maxOptions{org: org})
					body := ask(strings.Replace(chatToolBody(m.model, stream, `"max_tokens":1000,`), "Weather in Paris?", text, 1))
					if !strings.Contains(body, `"ttl"`) {
						t.Fatal("the body asks for no lifetime")
					}
					owed := func(limit int) float64 { return (float64(tokens)*2.5*m.in + float64(limit)*m.out) / 1e6 }
					for _, share := range []float64{0.65, 0.8, 0.99} {
						usd := share * owed(1000)
						w := maxCall(srv, "/v1/chat/completions", body, maxCostHdr, usdHeader(usd))
						for _, call := range up.calls() {
							t.Fatalf("HTTP %d, sent with a limit of %d and a maximum of $%g, and costs $%g", w.Code, call.limit(), usd, owed(call.limit()))
						}
					}
					w := maxCall(srv, "/v1/chat/completions", body, maxCostHdr, usdHeader(1.3*owed(1000)))
					if calls := up.calls(); w.Code != http.StatusOK || len(calls) != 1 || calls[0].path != "/v1/responses" || calls[0].limit() != 1000 {
						t.Errorf("with 1.3 times its price: HTTP %d, %d calls: %.300s", w.Code, len(calls), w.Body)
					}
				})
			})
		}
	}
}

// An organization's own price has no price for a cache write: the write is charged at it
// times the listed ratio, and a maximum counts the same.
func TestCacheWritesAtTheOrganizationsPriceStayUnderTheMaximum(t *testing.T) {
	var text string
	for _, p := range densePrompts() {
		if p.name == "hex words" {
			text = strings.Repeat(p.text+" ", 40) // 0.88 tokens for a byte
		}
	}
	in, out := 2e-6, 1e-5
	both := func(in, out *float64) *tenant.OrgConfig {
		return &tenant.OrgConfig{ModelDatabase: &tenant.ModelDatabaseOrgConfig{Overrides: map[string]*tenant.ModelOverrideOrgConfig{
			"gpt-6-sol": {Pricing: &tenant.PricingOverrideOrg{InputPerToken: in, OutputPerToken: out}}}}}
	}
	custom := func(in, out float64) *tenant.OrgConfig {
		return &tenant.OrgConfig{CostTracking: &tenant.CostTrackingConfig{Enabled: true,
			CustomPricing: map[string]*tenant.CustomPricing{"gpt-6-sol": {InputPerMTok: in, OutputPerMTok: out}}}}
	}
	for _, tc := range []struct {
		name string
		org  *tenant.OrgConfig
		free bool
	}{
		{"custom_pricing", custom(2, 10), false},
		{"model_database", both(&in, &out), false},
		{"model_database, only the input", both(&in, nil), false},
		{"a free input", custom(0, 10), true},
		{"free", custom(0, 0), true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			bothShapes(t, func(t *testing.T, stream bool) {
				up := &openAIEndpoints{prompt: int(float64(len(text)) * 0.88)}
				srv, run := responsesGateway(t, up, maxOptions{org: tc.org})
				body := strings.Replace(chatToolBody("gpt-6-sol", stream, `"max_tokens":1000,`), "Weather in Paris?", text, 1)
				served := 0
				for _, usd := range []float64{0.02, 0.18, 0.19, 0.20, 0.205, 0.21, 0.26} {
					name := usdHeader(usd)
					w := maxCall(srv, "/v1/chat/completions", body, maxCostHdr, name, "x-agentcc-run-id", name)
					// A run counts an estimate for a price of 0, which nothing records.
					if charged := run(name).SpentMicros; tc.name != "free" && float64(charged) > usd*1e6 {
						t.Errorf("charged %d micros with a maximum of $%g", charged, usd)
					}
					if w.Code == http.StatusOK {
						served++
					} else if tc.free {
						t.Errorf("a maximum of $%g: HTTP %d: %.200s", usd, w.Code, w.Body)
					}
				}
				if served == 0 {
					t.Error("no maximum was high enough")
				}
			})
		})
	}
}

// The fields for the cache and the moderation go out beside the checked limit.
func TestTheCheckedLimitIsSentBesideTheCacheFields(t *testing.T) {
	bothShapes(t, func(t *testing.T, stream bool) {
		up := &openAIEndpoints{prompt: 75}
		srv, _ := responsesGateway(t, up, maxOptions{})
		body := chatToolBody("gpt-6.1-sol", stream, `"max_tokens":2000,"prompt_cache_retention":"24h","prompt_cache_options":{"mode":"explicit"},"moderation":{"model":"omni-moderation-latest"},`)
		body = strings.Replace(body, `"content":"Weather in Paris?"`, `"content":[{"type":"text","text":"Weather in Paris?","prompt_cache_breakpoint":{"mode":"explicit"}}]`, 1)
		w := maxCall(srv, "/v1/chat/completions", body, maxCostHdr, usdHeader(paysFor("gpt-6.1-sol", 1000)))
		calls := up.calls()
		if w.Code != http.StatusOK || len(calls) != 1 {
			t.Fatalf("HTTP %d, sent %v: %s", w.Code, calls, w.Body)
		}
		sent, _ := json.Marshal(calls[0].body)
		for _, field := range []string{"prompt_cache_retention", "prompt_cache_options", "moderation", "prompt_cache_breakpoint"} {
			if !strings.Contains(string(sent), `"`+field+`":`) {
				t.Errorf("%s is not sent: %s", field, sent)
			}
		}
		if n := calls[0].limit(); n < 256 || n >= 2000 || fmt.Sprint(n) != w.Header().Get(agentbudget.HeaderMaxTokensClamped) {
			t.Errorf("sent with a limit of %d, want the lowered one: %s", n, sent)
		}
	})
}
