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

// paysFor is a maximum in dollars for a short prompt with a tool, which counts as fewer
// than 100 tokens, and output tokens on model.
func paysFor(model string, output int) float64 {
	price := openAIPrice[model]
	return (100*price[0] + float64(output)*price[1]) / 1e6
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
				sent         []int    // the limits; -1 is a lowered one, 0 is none
			}{
				{"max_tokens", `"max_tokens":2000,`, 0, 0, []string{m.model}, []int{1000}, []int{-1}},
				{"max_completion_tokens", `"max_completion_tokens":2000,`, 0, 0, []string{m.model}, []int{1000}, []int{-1}},
				{"both", `"max_tokens":3000,"max_completion_tokens":2000,`, 0, 0, []string{m.model}, []int{1000}, []int{-1}},
				{"a limit that fits", `"max_tokens":2000,`, 0, 0, []string{m.model}, []int{4000}, []int{2000}},
				{"no limit", "", 0, 0, []string{m.model}, []int{1000}, []int{-1}},
				{"no limit, the default fits", "", 0, 0, []string{m.model}, []int{6000}, []int{0}},
				{"a retry", `"max_tokens":1000,`, 1, 1, []string{m.model}, []int{1000, 400}, []int{1000, -1}},
				{"a fallback from chat", `"max_tokens":1000,`, 1, 0, []string{onChat, m.model}, []int{1000, 400}, []int{1000, -1}},
				{"a fallback to chat", `"max_tokens":1000,`, 1, 0, []string{m.model, onChat}, []int{1000, 400}, []int{1000, -1}},
			} {
				t.Run(m.model+"/"+tc.name, func(t *testing.T) {
					up := &openAIEndpoints{prompt: 20, drops: tc.drops}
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
						if want := tc.sent[i]; want >= 0 && call.limit() != want {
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

// A call that can cost more than the price per token is sent there too: on an own key a
// maximum counts the estimate.
func TestADearerCallIsSentOverResponses(t *testing.T) {
	bothShapes(t, func(t *testing.T, stream bool) {
		for _, m := range onResponses {
			t.Run(m.model, func(t *testing.T) {
				up := &openAIEndpoints{prompt: 75}
				srv, _ := responsesGateway(t, up, maxOptions{})
				w := maxCall(srv, "/v1/chat/completions", chatToolBody(m.model, stream, `"max_tokens":1000,"service_tier":"priority",`+m.extra), maxCostHdr, "1")
				if calls := up.calls(); w.Code != http.StatusOK || len(calls) != 1 || calls[0].limit() != 1000 {
					t.Errorf("HTTP %d, sent %v, want one call with the caller's limit: %s", w.Code, calls, w.Body)
				}
			})
		}
	})
}

// A model that is free for an organization, by its own price, fits a low maximum with a
// long prompt.
func TestAFreePriceOfTheOrganizationFitsALowMaximum(t *testing.T) {
	text := strings.Repeat("The quick brown fox jumps over the lazy dog. ", 2_000)
	for name, price := range map[string]*tenant.CustomPricing{"a free input": {OutputPerMTok: 10}, "free": {}} {
		t.Run(name, func(t *testing.T) {
			bothShapes(t, func(t *testing.T, stream bool) {
				up := &openAIEndpoints{prompt: 20_000}
				srv, _ := responsesGateway(t, up, maxOptions{org: &tenant.OrgConfig{CostTracking: &tenant.CostTrackingConfig{Enabled: true,
					CustomPricing: map[string]*tenant.CustomPricing{"gpt-6-sol": price}}}})
				body := strings.Replace(chatToolBody("gpt-6-sol", stream, `"max_tokens":1000,`), "Weather in Paris?", text, 1)
				if w := maxCall(srv, "/v1/chat/completions", body, maxCostHdr, "0.02"); w.Code != http.StatusOK {
					t.Errorf("HTTP %d: %.200s", w.Code, w.Body)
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
