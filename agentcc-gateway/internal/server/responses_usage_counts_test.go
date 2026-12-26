package server

import (
	"context"
	"fmt"
	"io"
	"maps"
	"math"
	"net"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	ks "github.com/futureagi/agentcc-gateway/internal/keyscope"
	"github.com/futureagi/agentcc-gateway/internal/metrics"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	costplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	keyscopeplugin "github.com/futureagi/agentcc-gateway/internal/plugins/keyscope"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

// reportingOpenAI answers "hello" and says that it used in and out tokens, nearly all of
// them for reasoning: on the Responses API and on chat completions, each in its form.
func reportingOpenAI(t *testing.T, in, out int) (upstream *httptest.Server, overResponses, overChat *atomic.Int32) {
	t.Helper()
	overResponses, overChat = new(atomic.Int32), new(atomic.Int32)
	upstream = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		stream := strings.Contains(string(body), `"stream":true`)
		w.Header().Set("Content-Type", "application/json")
		if stream {
			w.Header().Set("Content-Type", "text/event-stream")
		}
		switch {
		case strings.HasSuffix(r.URL.Path, "/responses"):
			overResponses.Add(1)
			final := fmt.Sprintf(`{"id":"resp_1","object":"response","created_at":1790000000,"status":"completed","model":"m","output":[{"id":"msg_1","type":"message","status":"completed","role":"assistant","content":[{"type":"output_text","text":"hello","annotations":[]}]}],"usage":{"input_tokens":%d,"input_tokens_details":{"cached_tokens":0},"output_tokens":%d,"output_tokens_details":{"reasoning_tokens":%d},"total_tokens":%d}}`, in, out, out-2, in+out)
			if !stream {
				fmt.Fprint(w, final)
				return
			}
			fmt.Fprintf(w, "data: {\"type\":\"response.created\",\"response\":{\"id\":\"resp_1\"}}\n\ndata: {\"type\":\"response.output_text.delta\",\"delta\":\"hello\"}\n\ndata: {\"type\":\"response.completed\",\"response\":%s}\n\n", final)
		case strings.HasSuffix(r.URL.Path, "/chat/completions"):
			overChat.Add(1)
			usage := fmt.Sprintf(`"usage":{"prompt_tokens":%d,"completion_tokens":%d,"total_tokens":%d,"completion_tokens_details":{"reasoning_tokens":%d}}`, in, out, in+out, out-2)
			if !stream {
				fmt.Fprintf(w, `{"id":"c","object":"chat.completion","model":"m","choices":[{"index":0,"message":{"role":"assistant","content":"hello"},"finish_reason":"stop"}],%s}`, usage)
				return
			}
			fmt.Fprintf(w, "data: {\"id\":\"c\",\"model\":\"m\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"hello\"},\"finish_reason\":\"stop\"}]}\n\ndata: {\"id\":\"c\",\"model\":\"m\",\"choices\":[],%s}\n\ndata: [DONE]\n\n", usage)
		default:
			fmt.Fprint(w, `{"object":"list","data":[]}`)
		}
	}))
	t.Cleanup(upstream.Close)
	return upstream, overResponses, overChat
}

// atOpenAI is an entry at OpenAI's own host, whose connections go to upstream. Only
// there does a chat request with tools go over the Responses API.
func atOpenAI(upstream *httptest.Server) config.ProviderConfig {
	off := false
	return config.ProviderConfig{BaseURL: "http://api.openai.com", APIKey: "dummy", APIFormat: "openai", Type: "openai", AutoDiscover: &off,
		DialContext: func(ctx context.Context, network, _ string) (net.Conn, error) {
			return (&net.Dialer{}).DialContext(ctx, network, strings.TrimPrefix(upstream.URL, "http://"))
		}}
}

// On credits a call with tools that goes over the Responses API costs what the same
// tokens cost on chat completions, to the micro: not an estimate from the visible text.
func TestCallOverTheResponsesAPICostsTheTokensItReports(t *testing.T) {
	const want = 16800 // 1200 tokens in, 400 out
	for name, surface := range map[string]struct{ path, tool string }{
		"chat":     {"/v1/chat/completions", `{"type":"function","function":{"name":"f"}}`},
		"messages": {"/v1/messages", `{"name":"f","input_schema":{"type":"object"}}`},
	} {
		for _, tools := range []bool{false, true} {
			for _, stream := range []bool{false, true} {
				t.Run(fmt.Sprintf("%s/tools %t/stream %t", name, tools, stream), func(t *testing.T) {
					upstream, overResponses, overChat := reportingOpenAI(t, 1200, 400)
					org := managedOptIn()
					org.ManagedModels.AllowDataCollection = true
					g := newManagedTestGatewayWith(t, org, managedGatewayOptions{configure: func(cfg *config.Config) {
						entry := atOpenAI(upstream)
						entry.Managed = true
						cfg.Providers["openrouter"] = entry
					}})
					g.ledger.SetMicros("org-m", auth.USDToMicros(1))
					body := fmt.Sprintf(`{"model":"openai/gpt-6-sol","stream":%t,"max_tokens":500,"messages":[{"role":"user","content":"hi"}]`, stream)
					if tools {
						body += `,"tools":[` + surface.tool + `]`
					}
					w := postAs(g.srv, managedOrgKey, surface.path, body+"}")
					spent, held := settledAccount(t, g)
					records := g.outbox("org-m")
					if w.Code != http.StatusOK || overResponses.Load()+overChat.Load() != 1 || (overResponses.Load() == 1) != tools {
						t.Fatalf("status %d, %d calls over the Responses API and %d on chat completions: %s", w.Code, overResponses.Load(), overChat.Load(), w.Body.String())
					}
					if spent != want || held != 0 || len(records) != 1 || records[0]["usage_estimated"] == "1" {
						t.Errorf("charged %d, held %d, records %v; want %d, not estimated", spent, held, records, want)
					}
				})
			}
		}
	}
}

// budgetedKeyAt is a gateway with one key that has a budget, and an organization's own
// provider key at upstream.
func budgetedKeyAt(t *testing.T, upstream *httptest.Server) (*Server, *ks.Spend) {
	t.Helper()
	srv, spend, _ := ownKeyAt(t, upstream, map[string]string{"budget_limit_usd": "2", "budget_period": "monthly"})
	return srv, spend
}

// ownKeyAt is the same gateway with this budget, or none, and a probe that sees the
// recorded cost of each call.
func ownKeyAt(t *testing.T, upstream *httptest.Server, budget map[string]string) (*Server, *ks.Spend, *budgetSpendProbe) {
	t.Helper()
	metadata := map[string]string{"org_id": budgetStreamOrg}
	if budget != nil {
		metadata["scopes"] = "mcp,models"
		maps.Copy(metadata, budget)
	}
	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{Name: "one", Key: budgetStreamKey, KeyType: "internal", Metadata: metadata}}
	entry := atOpenAI(upstream)
	entry.Models = []string{"gpt-5.5", "gpt-5.6-sol"}
	cfg.Providers["openai"] = entry
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	keys, prices, spend, probe := auth.NewKeyStore(cfg.Auth), testModelDBPtr(), ks.NewSpend(nil), &budgetSpendProbe{}
	engine := pipeline.NewEngine(authplugin.New(keys, true), costplugin.New(true, prices.Load, nil, nil), keyscopeplugin.New(keys, spend), probe)
	srv := New(cfg, "", registry, engine, keys, nil, nil, metrics.NewRegistry(), prices, nil, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)
	return srv, spend, probe
}

// The budget of a gateway key counts such a call in full, streamed or not, also on the
// organization's own provider key: the call after the one that used it up is refused.
func TestCallOverTheResponsesAPICountsInTheKeysBudget(t *testing.T) {
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("stream %t", stream), func(t *testing.T) {
			upstream, overResponses, _ := reportingOpenAI(t, 100_000, 100_000)
			srv, spend := budgetedKeyAt(t, upstream)

			body := fmt.Sprintf(`{"model":"gpt-5.5","stream":%t,"reasoning_effort":"low","messages":[{"role":"user","content":"hi"}],"tools":[{"type":"function","function":{"name":"f"}}]}`, stream)
			if w := postAs(srv, budgetStreamKey, "/v1/chat/completions", body); w.Code != http.StatusOK || overResponses.Load() != 1 {
				t.Fatalf("first call: %d, %d over the Responses API: %s", w.Code, overResponses.Load(), w.Body.String())
			}
			if spent := keySpent(spend, "cfg_1", "2"); spent != 3_500_000 {
				t.Errorf("the key's spend is %d micros after the first call, want 3500000", spent)
			}
			if w := postAs(srv, budgetStreamKey, "/v1/chat/completions", body); w.Code != http.StatusPaymentRequired || overResponses.Load() != 1 {
				t.Errorf("second call: %d, %d over the Responses API; want 402 and no call", w.Code, overResponses.Load())
			}
		})
	}
}

// A stream that fails after a part of the answer costs the tokens that the provider says
// it used, as they cost in an answer that ended well. One that fails at once costs
// nothing, whatever it says.
func TestFailedStreamOverTheResponsesAPICostsTheTokensItReports(t *testing.T) {
	failed := func(in, out int) string {
		return fmt.Sprintf(`{"type":"response.failed","response":{"id":"resp_1","status":"failed","error":{"code":"server_error","message":"broken"},"usage":{"input_tokens":%d,"output_tokens":%d,"output_tokens_details":{"reasoning_tokens":398},"total_tokens":%d}}}`, in, out, in+out)
	}
	const text = "data: {\"type\":\"response.output_text.delta\",\"delta\":\"hello\"}\n\n"
	const refused = "data: {\"type\":\"response.output_item.added\",\"output_index\":1,\"item\":{\"id\":\"c\",\"type\":\"computer_call\"}}\n\n"
	completed := func(output string) string {
		return `{"type":"response.completed","response":{"id":"resp_1","status":"completed","output":[` + output + `],"usage":{"input_tokens":1200,"output_tokens":400,"total_tokens":1600}}}`
	}
	for name, tc := range map[string]struct {
		text, last string
		want       int64
	}{
		"after a part of the answer":           {text, failed(1200, 400), 16800},
		"at once":                              {"", failed(1200, 400), 0},
		"after an empty part":                  {strings.Replace(text, "hello", "", 1), failed(1200, 400), 0},
		"after a part of a call":               {"data: {\"type\":\"response.output_item.added\",\"output_index\":0,\"item\":{\"id\":\"f\",\"type\":\"function_call\",\"call_id\":\"c\",\"name\":\"f\"}}\n\n", failed(1200, 400), 16800},
		"a long answer":                        {text, failed(1200, 30000), 793800},
		"an item no chat answer can carry":     {text + refused, completed(""), 16800},
		"such an item, and the response fails": {text + refused, failed(1200, 400), 16800},
		"such an item at once":                 {refused, completed(""), 0},
		"such an item in the last event only":  {text, completed(`{"id":"c","type":"computer_call"}`), 16800},
		"it, and a call that never went out":   {"", completed(`{"id":"f","type":"function_call","call_id":"c","name":"f","arguments":"{}"},{"id":"c","type":"computer_call"}`), 0},
		"text after such an item goes nowhere": {text + refused + strings.Replace(text, "hello", "goodbye", 1), completed(""), 16800},
	} {
		for surface, tool := range map[string]string{"/v1/chat/completions": `{"type":"function","function":{"name":"f"}}`, "/v1/messages": `{"name":"f","input_schema":{"type":"object"}}`} {
			t.Run(name+surface, func(t *testing.T) {
				upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					_, _ = io.Copy(io.Discard, r.Body)
					if strings.HasSuffix(r.URL.Path, "/responses") {
						w.Header().Set("Content-Type", "text/event-stream")
						fmt.Fprintf(w, "data: {\"type\":\"response.created\",\"response\":{\"id\":\"resp_1\"}}\n\n%sdata: %s\n\n", tc.text, tc.last)
					}
				}))
				defer upstream.Close()
				org := managedOptIn()
				org.ManagedModels.AllowDataCollection = true
				g := newManagedTestGatewayWith(t, org, managedGatewayOptions{configure: func(cfg *config.Config) {
					entry := atOpenAI(upstream)
					entry.Managed = true
					cfg.Providers["openrouter"] = entry
				}})
				g.ledger.SetMicros("org-m", auth.USDToMicros(1))
				w := postAs(g.srv, managedOrgKey, surface, `{"model":"openai/gpt-6-sol","stream":true,"max_tokens":4096,"messages":[{"role":"user","content":"hi"}],"tools":[`+tool+`]}`)
				spent, held := settledAccount(t, g)
				if spent != tc.want || held != 0 || !strings.Contains(w.Body.String(), "error") || strings.Contains(w.Body.String(), "goodbye") {
					t.Errorf("charged %d, held %d, want %d; %d %s", spent, held, tc.want, w.Code, w.Body.String())
				}
			})
		}
	}
}

// On an organization's own key the tokens that the provider wrote to its cache are
// recorded at their own price, streamed or not.
func TestCacheWritesCostTheSameStreamedOrNot(t *testing.T) {
	const usage = `"usage":{"prompt_tokens":100000,"completion_tokens":300,"total_tokens":100300,"prompt_tokens_details":{"cached_tokens":20000,"cache_write_tokens":50000}}`
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("stream %t", stream), func(t *testing.T) {
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				_, _ = io.Copy(io.Discard, r.Body)
				if stream {
					w.Header().Set("Content-Type", "text/event-stream")
					fmt.Fprintf(w, "data: {\"id\":\"c\",\"model\":\"m\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"hello\"},\"finish_reason\":\"stop\"}]}\n\ndata: {\"id\":\"c\",\"model\":\"m\",\"choices\":[],%s}\n\ndata: [DONE]\n\n", usage)
					return
				}
				w.Header().Set("Content-Type", "application/json")
				fmt.Fprintf(w, `{"id":"c","object":"chat.completion","model":"m","choices":[{"index":0,"message":{"role":"assistant","content":"hello"},"finish_reason":"stop"}],%s}`, usage)
			}))
			defer upstream.Close()
			srv, spend := budgetedKeyAt(t, upstream)
			if w := postAs(srv, budgetStreamKey, "/v1/chat/completions", fmt.Sprintf(`{"model":"gpt-5.6-sol","stream":%t,"messages":[{"role":"user","content":"hi"}]}`, stream)); w.Code != http.StatusOK {
				t.Fatalf("%d %s", w.Code, w.Body.String())
			}
			if spent := keySpent(spend, "cfg_1", "2"); spent != 481_500 {
				t.Errorf("recorded %d micros, want 481500", spent)
			}
		})
	}
}

// On an organization's own key, with a budget or without, such a stream is recorded at the
// tokens that the provider tells as well. When it tells none, the estimate from the text
// stays.
func TestFailedStreamOnAnOwnKeyIsRecordedAtTheTokensItReports(t *testing.T) {
	estimated := func(micros float64) bool { return micros > 0 && micros < 2_000 }
	for name, tc := range map[string]struct {
		usage string
		right func(micros float64) bool
	}{
		"counts":    {`{"input_tokens":1200,"output_tokens":400}`, func(micros float64) bool { return micros == 18_000 }},
		"no counts": {`{}`, estimated},
		"no usage":  {`"none"`, estimated},
	} {
		for path, body := range map[string]string{
			"/v1/chat/completions": `{"model":"gpt-5.6-sol","stream":true,"messages":[{"role":"user","content":"hi"}],"max_tokens":4096,"tools":[{"type":"function","function":{"name":"f"}}]}`,
			"/v1/messages":         `{"model":"gpt-5.6-sol","stream":true,"messages":[{"role":"user","content":"hi"}],"max_tokens":4096,"tools":[{"name":"f","input_schema":{"type":"object"}}]}`,
			"/v1beta/models/gpt-5.6-sol:streamGenerateContent?alt=sse": `{"contents":[{"role":"user","parts":[{"text":"hi"}]}],"tools":[{"functionDeclarations":[{"name":"f"}]}]}`,
		} {
			for _, budget := range []map[string]string{nil, {"budget_limit_usd": "2", "budget_period": "monthly"}} {
				if budget != nil && strings.HasPrefix(path, "/v1beta") {
					continue // such a key cannot call the Gemini routes
				}
				t.Run(fmt.Sprintf("%s%s budget %t", name, path, budget != nil), func(t *testing.T) {
					upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
						_, _ = io.Copy(io.Discard, r.Body)
						w.Header().Set("Content-Type", "text/event-stream")
						fmt.Fprintf(w, "data: {\"type\":\"response.output_text.delta\",\"delta\":\"hello\"}\n\ndata: {\"type\":\"response.failed\",\"response\":{\"id\":\"resp_1\",\"status\":\"failed\",\"error\":{\"message\":\"broken\"},\"usage\":%s}}\n\n", tc.usage)
					}))
					defer upstream.Close()
					srv, spend, probe := ownKeyAt(t, upstream, budget)
					w := postAs(srv, budgetStreamKey, path, body)
					calls := probe.observations()
					if len(calls) != 1 || !strings.Contains(w.Body.String(), "broken") {
						t.Fatalf("%d calls recorded: %s", len(calls), w.Body.String())
					}
					usd, _ := strconv.ParseFloat(calls[0].cost, 64)
					if micros := math.Round(usd * 1e6); !tc.right(micros) {
						t.Errorf("recorded %v micros", micros)
					}
					if spent := float64(keySpent(spend, "cfg_1", "2")); budget != nil && !tc.right(spent) {
						t.Errorf("the key's budget counts %v micros", spent)
					}
				})
			}
		}
	}
}

// Counts that a provider writes as 1200.0 or "400" are read on every route: they do not
// cost the answer, and the call has its exact cost.
func TestCountsInAnotherFormArePriced(t *testing.T) {
	const chat = `{"prompt_tokens":1200.0,"completion_tokens":"400","prompt_tokens_details":{"cached_tokens":200.0}}`
	const responses = `{"input_tokens":1200.0,"output_tokens":"400","input_tokens_details":{"cached_tokens":200.0}}`
	for path, answers := range map[string]map[bool]string{
		"/v1/chat/completions": {
			false: `{"id":"c","object":"chat.completion","model":"gpt-5.5","choices":[{"index":0,"message":{"role":"assistant","content":"hello"},"finish_reason":"stop"}],"usage":` + chat + `}`,
			true:  "data: {\"id\":\"c\",\"object\":\"chat.completion.chunk\",\"model\":\"gpt-5.5\",\"choices\":[{\"index\":0,\"delta\":{\"content\":\"hello\"},\"finish_reason\":\"stop\"}]}\n\ndata: {\"id\":\"c\",\"object\":\"chat.completion.chunk\",\"model\":\"gpt-5.5\",\"choices\":[],\"usage\":" + chat + "}\n\ndata: [DONE]\n\n",
		},
		"/v1/responses": {
			false: `{"id":"r","object":"response","status":"completed","model":"gpt-5.5","output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"hello"}]}],"usage":` + responses + `}`,
			true:  "event: response.output_text.delta\ndata: {\"type\":\"response.output_text.delta\",\"delta\":\"hello\"}\n\nevent: response.completed\ndata: {\"type\":\"response.completed\",\"response\":{\"id\":\"r\",\"object\":\"response\",\"status\":\"completed\",\"model\":\"gpt-5.5\",\"output\":[],\"usage\":" + responses + "}}\n\n",
		},
	} {
		for stream, answer := range answers {
			t.Run(fmt.Sprintf("%s stream %t", path, stream), func(t *testing.T) {
				upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					_, _ = io.Copy(io.Discard, r.Body)
					w.Header().Set("Content-Type", map[bool]string{true: "text/event-stream", false: "application/json"}[stream])
					_, _ = io.WriteString(w, answer)
				}))
				defer upstream.Close()
				srv, _, probe := ownKeyAt(t, upstream, nil)
				w := postAs(srv, budgetStreamKey, path, fmt.Sprintf(`{"model":"gpt-5.5","stream":%t,"messages":[{"role":"user","content":"hi"}],"input":"hi"}`, stream))
				calls := probe.observations()
				if w.Code != http.StatusOK || !strings.Contains(w.Body.String(), "hello") || len(calls) != 1 {
					t.Fatalf("%d, %d calls recorded: %s", w.Code, len(calls), w.Body.String())
				}
				// 1,000 tokens at the full price, 200 at that of cached ones, 400 written.
				if usd, _ := strconv.ParseFloat(calls[0].cost, 64); math.Round(usd*1e6) != 17_100 {
					t.Errorf("recorded %s USD, want 0.0171", calls[0].cost)
				}
			})
		}
	}
}
