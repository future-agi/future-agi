package server

import (
	"fmt"
	"io"
	"math"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing/admission"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/plugins/agentbudget"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/providers/anthropic"
	"github.com/futureagi/agentcc-gateway/internal/providers/bedrock"
	"github.com/futureagi/agentcc-gateway/internal/providers/cohere"
	"github.com/futureagi/agentcc-gateway/internal/providers/gemini"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// The maximum of a call on the organization's own key: what the price per token
// does not cover, and what a run counts.

// answering is an upstream that gives every call the same answer.
func answering(t *testing.T, answer http.HandlerFunc) *billingUpstream {
	t.Helper()
	u := &billingUpstream{Server: httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodPost {
			answer(w, r)
		}
	}))}
	t.Cleanup(u.Close)
	return u
}

// A stream that breaks after a part of the answer counts in its run at the cost
// that was recorded for it, or at the most that it can have cost when that is
// more. Without a maximum only the recorded cost is known.
func TestACutStreamCountsInItsRun(t *testing.T) {
	const words, most = 1_000, 8_590 // sent before the cut; micros for 2,000 tokens and the prompt, less a few
	for _, tc := range []struct {
		name    string
		headers []string
		least   int64
	}{
		{"a run id and no limit", nil, words * 4},
		{"a run with a budget", []string{"x-agentcc-budget-usd", "1.000000"}, most},
	} {
		t.Run(tc.name, func(t *testing.T) {
			up := answering(t, func(w http.ResponseWriter, _ *http.Request) {
				w.Header().Set("Content-Type", "text/event-stream")
				for range 5 {
					fmt.Fprintf(w, "data: {\"id\":\"c\",\"object\":\"chat.completion.chunk\",\"model\":\"gpt-cheap\",\"choices\":[{\"index\":0,\"delta\":{\"content\":%q}}]}\n\n", strings.Repeat("word ", words/5))
					w.(http.Flusher).Flush()
				}
				panic(http.ErrAbortHandler)
			})
			srv, run := maxRunGateway(t, up, maxOptions{cost: true})
			maxCall(srv, "/v1/chat/completions", maxBody("gpt-cheap", "hi", `,"max_tokens":2000`, true), append(tc.headers, "x-agentcc-run-id", "cut")...)
			if st := run("cut"); st.SpentMicros < tc.least || st.HeldMicros != 0 {
				t.Errorf("run %+v, want at least %d spent and nothing held", st, tc.least)
			}
		})
	}
}

// Two fields make a provider charge more than the listed price of its tokens. A
// call with a cost limit is refused for any value that is not known to cost the
// listed price or less, wherever the field stands; without a limit it is served.
func TestAFieldThatRaisesThePriceIsRefusedUnderAMaximum(t *testing.T) {
	limits := map[string][]string{
		"a maximum":     {maxCostHdr, "0.05"},
		"a run budget":  {"x-agentcc-run-id", "r", "x-agentcc-budget-usd", "0.05"},
		"what is left":  {"x-agentcc-budget-remaining-usd", "0.05"},
		"a call budget": {"x-agentcc-budget-usd", "0.05"},
	}
	send := func(t *testing.T, o maxOptions, path, extra string, headers ...string) (*httptest.ResponseRecorder, int) {
		t.Helper()
		up := startBillingUpstream(t)
		srv, _ := maxRunGateway(t, up, o)
		w := maxCall(srv, path, maxBody("gpt-cheap", "hi", `,"max_tokens":300`+extra, false), headers...)
		return w, len(up.calls())
	}
	for _, tc := range []struct{ extra, field string }{
		{`,"service_tier":""`, ""}, {`,"service_tier":null`, ""}, {`,"service_tier":"auto"`, ""}, {`,"service_tier":"default"`, ""},
		{`,"service_tier":"standard"`, ""}, {`,"service_tier":"standard_only"`, ""}, {`,"service_tier":"on_demand"`, ""}, {`,"service_tier":"flex"`, ""},
		{`,"service_tier":"priority"`, "service_tier"}, {`,"service_tier":"fast"`, "service_tier"}, {`,"service_tier":"AUTO"`, "service_tier"},
		{`,"extra_body":{"service_tier":"priority"}`, "service_tier"},
		{`,"speed":""`, ""}, {`,"speed":null`, ""}, {`,"speed":"standard"`, ""},
		{`,"SERVICE_TIER":"priority"`, "service_tier"}, {`,"SERVICE_TIER":"flex"`, ""}, {`,"extra_body":{"Service_Tier":"priority"}`, "service_tier"},
		{`,"Speed":"fast"`, "speed"}, {`,"Speed":"standard"`, ""}, {`,"extra_body":{"SPEED":"fast"}`, "speed"},
		{`,"speed":"fast"`, "speed"}, {`,"speed":2`, "speed"}, {`,"extra_body":{"speed":"fast"}`, "speed"},
	} {
		for _, path := range []string{"/v1/chat/completions", "/v1/messages"} {
			if path == "/v1/messages" && strings.Contains(tc.extra, "extra_body") {
				continue // not a field of Messages: it is not read and not sent
			}
			t.Run(path+tc.extra, func(t *testing.T) {
				w, calls := send(t, maxOptions{}, path, tc.extra, limits["a maximum"]...)
				if tc.field == "" {
					if w.Code != http.StatusOK || calls != 1 {
						t.Fatalf("HTTP %d, %d calls sent: %s", w.Code, calls, w.Body)
					}
					return
				}
				if w.Code != http.StatusPaymentRequired || calls != 0 || errorCode(t, w) != "call_cap_unenforceable" || !strings.Contains(w.Body.String(), `The field \"`+tc.field+`\"`) || !strings.Contains(w.Body.String(), "without a cost limit or a run budget") {
					t.Fatalf("HTTP %d, %d calls sent, want a 402 that names %s: %s", w.Code, calls, tc.field, w.Body)
				}
				if w, calls = send(t, maxOptions{}, path, tc.extra); w.Code != http.StatusOK || calls != 1 {
					t.Errorf("without a limit: HTTP %d, %d calls sent: %s", w.Code, calls, w.Body)
				}
				if w, calls = send(t, maxOptions{unpriced: true}, path, tc.extra, limits["a maximum"]...); w.Code != http.StatusOK || calls != 1 {
					t.Errorf("unpriced_under_cap allow: HTTP %d, %d calls sent: %s", w.Code, calls, w.Body)
				}
			})
		}
	}
	for name, headers := range limits {
		if w, calls := send(t, maxOptions{}, "/v1/chat/completions", `,"service_tier":"priority"`, headers...); w.Code != http.StatusPaymentRequired || calls != 0 {
			t.Errorf("%s: HTTP %d, %d calls sent, want a 402: %s", name, w.Code, calls, w.Body)
		}
	}
	// The Responses API refuses every cost limit, also in the background, so the
	// fields need no check there.
	for _, extra := range []string{"", `,"background":true`, `,"service_tier":"priority"`} {
		w, calls := send(t, maxOptions{}, "/v1/responses", `,"input":"hi"`+extra, limits["a maximum"]...)
		if w.Code != http.StatusPaymentRequired || calls != 0 || errorCode(t, w) != "call_cap_unenforceable" {
			t.Errorf("responses %s: HTTP %d, %d calls sent: %s", extra, w.Code, calls, w.Body)
		}
	}
}

// Of two spellings the gateway sends one, or both: what goes out under a maximum
// never asks for the dearer tier.
func TestTheDearerSpellingOfAFieldIsNotSentUnderAMaximum(t *testing.T) {
	for _, extra := range []string{
		`,"service_tier":"auto","SERVICE_TIER":"priority"`, `,"SERVICE_TIER":"priority","service_tier":"auto"`,
		`,"Service_Tier":"auto","SERVICE_TIER":"priority"`, `,"SERVICE_TIER":"priority","Service_Tier":"auto"`,
		`,"service_tier":"priority","SERVICE_TIER":"auto"`, `,"service_tier":"auto","extra_body":{"SERVICE_TIER":"priority"}`,
		`,"speed":"standard","Speed":"fast"`, `,"Speed":"fast","speed":"standard"`, `,"SPEED":"standard","Speed":"fast"`,
		`,"speed":"standard","extra_body":{"Speed":"fast"}`,
	} {
		for _, path := range []string{"/v1/chat/completions", "/v1/messages"} {
			t.Run(path+extra, func(t *testing.T) {
				var mu sync.Mutex
				var sent []string
				up := answering(t, func(w http.ResponseWriter, r *http.Request) {
					b, _ := io.ReadAll(r.Body)
					mu.Lock()
					defer mu.Unlock()
					sent = append(sent, string(b))
					w.WriteHeader(http.StatusBadRequest)
				})
				srv := adapterGateway(t, up, "gpt-cheap", maxOptions{}, nil)
				w := maxCall(srv, path, maxBody("gpt-cheap", "hi", `,"max_tokens":300`+extra, false), maxCostHdr, "0.05")
				mu.Lock()
				defer mu.Unlock()
				t.Logf("HTTP %d %s, sent %v", w.Code, errorCode(t, w), sent)
				if len(sent) == 0 && w.Code != http.StatusPaymentRequired && w.Code != http.StatusBadRequest {
					t.Errorf("HTTP %d and nothing sent: %s", w.Code, w.Body)
				}
				if all := strings.Join(sent, ""); strings.Contains(all, "priority") || strings.Contains(all, "fast") {
					t.Errorf("sent %s", all)
				}
			})
		}
	}
}

// A field can be sent in another spelling, or with an escaped name. On every
// route the call is then refused under a maximum, or goes out without the field.
func TestNoSpellingOfADearerFieldIsSentUnderAMaximum(t *testing.T) {
	for _, field := range []string{`"Speed":"fast"`, `"SERVICE_TIER":"priority"`, `"\u0073peed":"fast"`, `"\u0073ervice_tier":"priority"`} {
		for _, route := range []struct{ name, path, extra string }{
			{"chat", "/v1/chat/completions", `,` + field},
			{"extra_body", "/v1/chat/completions", `,"extra_body":{` + field + `}`},
			{"Messages", "/v1/messages", `,` + field},
			{"Responses", "/v1/responses", `,"input":"hi",` + field},
		} {
			t.Run(route.name+"/"+field, func(t *testing.T) {
				var mu sync.Mutex
				var sent []string
				up := answering(t, func(w http.ResponseWriter, r *http.Request) {
					b, _ := io.ReadAll(r.Body)
					mu.Lock()
					defer mu.Unlock()
					sent = append(sent, string(b))
					w.WriteHeader(http.StatusBadRequest)
				})
				srv := adapterGateway(t, up, "gpt-cheap", maxOptions{}, nil)
				w := maxCall(srv, route.path, maxBody("gpt-cheap", "hi", `,"max_tokens":300`+route.extra, false), maxCostHdr, "0.05")
				mu.Lock()
				defer mu.Unlock()
				t.Logf("HTTP %d %s, sent %v", w.Code, errorCode(t, w), sent)
				if all := strings.Join(sent, ""); strings.Contains(all, "priority") || strings.Contains(all, "fast") {
					t.Errorf("sent %s", all)
				}
				if len(sent) == 0 && w.Code != http.StatusPaymentRequired {
					t.Errorf("HTTP %d and nothing sent, want a 402: %s", w.Code, w.Body)
				}
			})
		}
	}
}

// adapterGateway is newMaxGateway with another adapter in front of up.
func adapterGateway(t *testing.T, up *billingUpstream, model string, o maxOptions, adapter func(id string, pc config.ProviderConfig) (providers.Provider, error)) *Server {
	t.Helper()
	srv, _ := maxRunGateway(t, up, o)
	if adapter != nil {
		pc := config.ProviderConfig{BaseURL: up.URL, APIKey: "dummy", Models: []string{model}}
		p, err := adapter("openai", pc)
		if err != nil {
			t.Fatal(err)
		}
		srv.handlers.registry.RegisterProvider("openai", p, pc.Models)
	}
	return srv
}

// A tool that the provider runs has its own fee and adds text to the prompt, so a
// maximum for one call refuses it. A tool that the caller runs passes, and so does
// what the adapter does not send.
func TestAToolThatTheProviderRunsIsRefusedUnderAMaximum(t *testing.T) {
	type adapter = func(id string, pc config.ProviderConfig) (providers.Provider, error)
	toAnthropic := adapter(func(id string, pc config.ProviderConfig) (providers.Provider, error) { return anthropic.New(id, pc) })
	toGemini := adapter(func(id string, pc config.ProviderConfig) (providers.Provider, error) { return gemini.New(id, pc) })
	toCohere := adapter(func(id string, pc config.ProviderConfig) (providers.Provider, error) { return cohere.New(id, pc) })
	toBedrock := adapter(func(id string, pc config.ProviderConfig) (providers.Provider, error) {
		pc.AWSRegion, pc.AWSAccessKeyID, pc.AWSSecretAccessKey = "us-east-1", "dummy", "dummy"
		return bedrock.New(id, pc)
	})
	const fn = `{"type":"function","function":{"name":"web_search","parameters":{"type":"object"}}}`
	tools := func(entry string) string { return `,"tools":[` + fn + `,` + entry + `]` }
	for _, tc := range []struct {
		extra   string
		adapter adapter // nil is an OpenAI format, on a GPT model
		tool    string  // "" passes
	}{
		{tools(`{"type":"web_search_20250305","name":"web_search"}`), toAnthropic, "web_search_20250305"},
		{tools(`{"type":"web_fetch_20250910","name":"web_fetch"}`), toAnthropic, "web_fetch_20250910"},
		{tools(`{"type":"code_execution_20250825","name":"code_execution"}`), toAnthropic, "code_execution_20250825"},
		{tools(`{"type":"mcp_toolset","mcp_server_name":"a"}`), toAnthropic, "mcp_toolset"},
		{tools(`{"type":"nobody_knows_it"}`), toAnthropic, "nobody_knows_it"},
		{tools(`{"type":"nobody_knows_it"}`), nil, "nobody_knows_it"},
		{tools(`{"a":{},"b":{}}`), nil, "tools"},
		{tools(`{"type":"openrouter:web_search"}`), nil, "openrouter:web_search"},
		{tools(`{"google_search":{}}`), nil, "google_search"},
		{tools(`{"googleSearch":{}}`), toGemini, "google_search"},
		{tools(`{"google_search_retrieval":{}}`), toGemini, "google_search_retrieval"},
		{tools(`{"type":"url_context"}`), toGemini, "url_context"},
		{`,"mcp_servers":[{"type":"url","url":"https://example.test","name":"a"}]`, nil, "mcp_servers"},
		{`,"MCP_Servers":[{"type":"url","url":"https://example.test","name":"a"}]`, nil, "mcp_servers"},
		{`,"mcp_servers":[],"MCP_Servers":[{"type":"url","url":"https://example.test","name":"a"}]`, nil, "mcp_servers"},
		{`,"web_search_options":{}`, nil, "web_search_options"},
		{`,"web_search_options":{ }`, nil, "web_search_options"},
		{`,"Web_Search_Options":{}`, nil, "web_search_options"},
		{`,"extra_body":{"Web_Search_Options":{}}`, nil, "web_search_options"},
		{`,"extra_body":{"web_search_options":{}}`, nil, "web_search_options"},
		{`,"search_parameters":{"mode":"on"}`, nil, "search_parameters"},

		{tools(`{"type":"bash_20250124","name":"bash"}`), toAnthropic, ""},
		{tools(`{"type":"text_editor_20250728","name":"e"}`), toAnthropic, ""},
		{tools(`{"type":"computer_20250124","name":"computer","display_width_px":1,"display_height_px":1}`), toAnthropic, ""},
		{tools(`{"type":"memory_20250818","name":"memory"}`), toAnthropic, ""},
		{tools(`{"type":"custom","custom":{"name":"c"}}`), nil, ""},
		{`,"tools":[` + fn + `]`, nil, ""},
		{`,"web_search_options":null,"mcp_servers":[]`, nil, ""},
		{`,"web_search_options":[ ],"mcp_servers":[ ]`, nil, ""},
		{`,"mcp_servers":{ }`, nil, ""},
		// Not sent by these adapters.
		{`,"web_search_options":{},"mcp_servers":[{"type":"url","url":"https://example.test","name":"a"}]`, toAnthropic, ""},
		{tools(`{"type":"nobody_knows_it"}`), toGemini, ""},
		{tools(`{"type":"nobody_knows_it"}`), toCohere, ""},
		{tools(`{"type":"nobody_knows_it"}`), toBedrock, ""},
		{`,"plugins":[{"id":"web"}]`, nil, ""}, // the address is not OpenRouter's
	} {
		t.Run(tc.extra, func(t *testing.T) {
			model := "gpt-cheap"
			if strings.Contains(tc.extra, "_2025") {
				model = "claude-haiku-4-5" // only a Claude model gets Claude's tools
			}
			send := func(o maxOptions, headers ...string) (*httptest.ResponseRecorder, string) {
				var mu sync.Mutex
				var sent string
				up := answering(t, func(w http.ResponseWriter, r *http.Request) {
					b, _ := io.ReadAll(r.Body)
					mu.Lock()
					defer mu.Unlock()
					sent = string(b)
					w.WriteHeader(http.StatusBadRequest) // the answer does not matter here
				})
				srv := adapterGateway(t, up, model, o, tc.adapter)
				w := maxCall(srv, "/v1/chat/completions", maxBody(model, "hi", `,"max_tokens":300`+tc.extra, false), headers...)
				mu.Lock()
				defer mu.Unlock()
				return w, sent
			}
			for name, headers := range map[string][]string{
				"a maximum": {maxCostHdr, "2"}, "a budget for the call": {"x-agentcc-budget-usd", "2"},
				"both kinds": {maxCostHdr, "2", "x-agentcc-run-id", "r", "x-agentcc-budget-usd", "2"},
			} {
				w, sent := send(maxOptions{}, headers...)
				if tc.tool == "" {
					if sent == "" {
						t.Errorf("%s: HTTP %d and nothing sent: %s", name, w.Code, w.Body)
					}
					if strings.Contains(sent, "nobody_knows_it") || strings.Contains(sent, `"plugins"`) || strings.Contains(sent, "example.test") {
						t.Errorf("%s: the adapter sent it: %s", name, sent)
					}
					continue
				}
				if w.Code != http.StatusPaymentRequired || sent != "" || errorCode(t, w) != "call_cap_unenforceable" || !strings.Contains(w.Body.String(), `The provider runs \"`+tc.tool+`\"`) {
					t.Errorf("%s: HTTP %d, sent %q, want a 402 that names %s: %s", name, w.Code, sent, tc.tool, w.Body)
				}
			}
			if tc.tool == "" {
				return
			}
			for name, headers := range map[string][]string{
				"no limit": nil, "a run budget": {"x-agentcc-run-id", "r", "x-agentcc-budget-usd", "2"}, "what is left": {"x-agentcc-budget-remaining-usd", "2"},
			} {
				if w, sent := send(maxOptions{}, headers...); sent == "" {
					t.Errorf("%s: HTTP %d and nothing sent: %s", name, w.Code, w.Body)
				}
			}
			if w, sent := send(maxOptions{unpriced: true}, maxCostHdr, "2"); sent == "" {
				t.Errorf("unpriced_under_cap allow: HTTP %d and nothing sent: %s", w.Code, w.Body)
			}
		})
	}
}

// Two ways to ask for a search exist only at OpenRouter.
func TestAnOpenRouterSearchIsRefusedUnderAMaximum(t *testing.T) {
	for _, tc := range []struct{ model, extra, tool string }{
		{"openai/gpt-6-sol", `,"plugins":[{"id":"web"}]`, "plugins"},
		{"openai/gpt-6-sol:online", "", ":online"},
		{"openai/gpt-6-sol", `,"plugins":[]`, ""},
		{"openai/gpt-6-sol", "", ""},
	} {
		t.Run(tc.model+tc.extra, func(t *testing.T) {
			cfg := ownKeyConfig(nil)
			cfg.Providers = map[string]*tenant.ProviderConfig{"openrouter": {APIKey: "org-key", APIFormat: "openai", Models: []string{tc.model}, Enabled: true}}
			cfg.CostTracking = &tenant.CostTrackingConfig{Enabled: true, CustomPricing: map[string]*tenant.CustomPricing{tc.model: {InputPerMTok: 1, OutputPerMTok: 4}}}
			for _, maximum := range []string{"", "0.5"} {
				g := newOwnKeyGateway(t, cfg)
				headers := map[string]string{}
				if maximum != "" {
					headers[maxCostHdr] = maximum
				}
				w := g.chat(t, limitBody(tc.model, `,"max_tokens":300`+tc.extra, false), headers)
				if refused := tc.tool != "" && maximum != ""; refused {
					if w.Code != http.StatusPaymentRequired || g.managed.calls() != 0 || !strings.Contains(w.Body.String(), `The provider runs \"`+tc.tool+`\"`) {
						t.Errorf("HTTP %d, %d calls, want a 402 that names %s: %s", w.Code, g.managed.calls(), tc.tool, w.Body)
					}
				} else if w.Code != http.StatusOK || g.managed.calls() != 1 {
					t.Errorf("maximum %q: HTTP %d, %d calls: %s", maximum, w.Code, g.managed.calls(), w.Body)
				}
			}
		})
	}
}

// A run with a budget sends a call with a web search, and counts its fee after it.
func TestARunCountsTheFeeOfASearch(t *testing.T) {
	spent := func(searches int) int64 {
		up := answering(t, func(w http.ResponseWriter, _ *http.Request) {
			w.Header().Set("Content-Type", "application/json")
			fmt.Fprintf(w, `{"id":"m","type":"message","role":"assistant","model":"claude-haiku-4-5","content":[{"type":"text","text":"ok"}],"stop_reason":"end_turn","usage":{"input_tokens":100,"output_tokens":10,"server_tool_use":{"web_search_requests":%d}}}`, searches)
		})
		srv, run := maxRunGateway(t, up, maxOptions{cost: true})
		pc := config.ProviderConfig{BaseURL: up.URL, APIKey: "dummy", Models: []string{"claude-haiku-4-5"}}
		p, err := anthropic.New("anthropic", pc)
		if err != nil {
			t.Fatal(err)
		}
		srv.handlers.registry.RegisterProvider("anthropic", p, pc.Models)
		w := maxCall(srv, "/v1/chat/completions", maxBody("claude-haiku-4-5", "hi", `,"max_tokens":300,"tools":[{"type":"web_search_20250305","name":"web_search"}]`, false),
			"x-agentcc-run-id", "s", "x-agentcc-budget-usd", "1.000000")
		if w.Code != http.StatusOK {
			t.Fatalf("HTTP %d: %s", w.Code, w.Body)
		}
		return run("s").SpentMicros
	}
	if none, two := spent(0), spent(2); none == 0 || two-none != 20_000 { // $10 for 1,000 searches
		t.Errorf("the run counts %d micros without a search and %d with two, want 20,000 more", none, two)
	}
}

// newOwnKeyGateway is newCappedLimitGateway with the prices of own keys as the
// gateway wires them.
func newOwnKeyGateway(t *testing.T, cfg *tenant.OrgConfig, plugins ...pipeline.Plugin) *managedTestGateway {
	t.Helper()
	var g *managedTestGateway
	caps := agentbudget.New(agentbudget.Deps{
		Settings: agentbudget.Settings{HoldTTL: time.Minute, ReserveDefaultOutputTokens: 4096, MarkupPercent: 5},
		Prices: func(providerID, model, endpointID string) (models.PriceCard, bool) {
			return g.srv.handlers.Deps().Prices(providerID, model, endpointID)
		},
		OwnKeyHop: func(rc *models.RequestContext, kind models.AttemptKind, providerID, model string) (admission.Hop, bool) {
			return ownKeyHop(g.cost)(rc, kind, providerID, model)
		},
	})
	g = newLimitGateway(t, cfg, append(plugins, caps)...)
	g.srv.handlers.SetRunBudget(caps)
	return g
}

// A provider that cannot be set up costs nothing, and what takes its place is
// checked at the price that is recorded for it. That is its own price, though the
// organization has a lower one for the model that the caller named. A later attempt
// does not change what the earlier ones count.
func TestTheReplacementOfAProviderIsCheckedAtItsOwnPrice(t *testing.T) {
	bothShapes(t, func(t *testing.T, stream bool) {
		for _, tc := range []struct {
			name    string
			hangUps int
			maximum float64
			sent    []bool // for each call, whether the caller's limit is kept
		}{
			{"an answer", 0, 1, []bool{true}},
			{"no answer, then an answer", 1, 1, []bool{true, true}},
			{"no answer, and room for one", 1, 0.25, []bool{true}},
		} {
			t.Run(tc.name, func(t *testing.T) {
				capture := &attemptsCapture{}
				g := newOwnKeyGateway(t, managedOptIn(), capture)
				goneThenServed(g)
				cfg := *g.tenants.Get("org-m")
				cfg.CostTracking = &tenant.CostTrackingConfig{Enabled: true, CustomPricing: map[string]*tenant.CustomPricing{"gone-mini": {InputPerMTok: 0.001, OutputPerMTok: 0.001}}}
				cfg.Routing.Retry = &tenant.RetryConfig{Enabled: true, MaxRetries: 1, OnStatusCodes: []int{http.StatusBadGateway}, InitialDelay: "1ms", MaxDelay: "1ms"}
				g.tenants.Set("org-m", &cfg)
				var calls int
				var mu sync.Mutex
				answer := upstreamStream(func(w http.ResponseWriter, _ *http.Request, model string) {
					mu.Lock()
					calls++
					first := calls <= tc.hangUps
					mu.Unlock()
					if first {
						w.Header().Set("Content-Length", "1000")
						_, _ = w.Write([]byte("{"))
						w.(http.Flusher).Flush()
						panic(http.ErrAbortHandler)
					}
					const usage = `{"prompt_tokens":10,"completion_tokens":2000,"total_tokens":2010}`
					if stream {
						w.Header().Set("Content-Type", "text/event-stream")
						fmt.Fprintf(w, "data: {\"id\":\"c\",\"object\":\"chat.completion.chunk\",\"model\":%q,\"choices\":[{\"index\":0,\"delta\":{\"content\":\"ok\"},\"finish_reason\":\"stop\"}],\"usage\":%s}\n\ndata: [DONE]\n\n", model, usage)
						return
					}
					w.Header().Set("Content-Type", "application/json")
					fmt.Fprintf(w, `{"id":"c","object":"chat.completion","model":%q,"choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}],"usage":%s}`, model, usage)
				})
				g.operator.responseWith.Store(&answer)
				g.operator.streamWith.Store(&answer)
				w := g.chat(t, limitBody("gone-mini", `,"max_tokens":2000`, stream), map[string]string{maxCostHdr: usdHeader(tc.maximum)})
				if got := g.operator.limits(); len(got) != len(tc.sent) {
					t.Fatalf("HTTP %d, limits sent %v, want %d calls: %s", w.Code, got, len(tc.sent), w.Body)
				}
				attempts, _, _, _ := capture.last()
				if w.Code != http.StatusOK {
					return // no attempt was left to record a cost
				}
				if len(attempts) != 1+len(tc.sent) || !attempts[0].NotSent || attempts[0].MostMicros() != 0 {
					t.Fatalf("attempts %+v, want the provider that was not called and %d more", attempts, len(tc.sent))
				}
				served := attempts[len(attempts)-1]
				if served.UpstreamCostMicros < 20_000 { // 2,000 tokens at $10 per million
					t.Fatalf("recorded %d micros, want the price of the model that answered", served.UpstreamCostMicros)
				}
				if counted := served.Pricing.CostOf(served.Usage); counted != served.UpstreamCostMicros || served.MostMicros() < counted {
					t.Errorf("checked at %d micros and at most %d, recorded %d", counted, served.MostMicros(), served.UpstreamCostMicros)
				}
			})
		}
	})
}

// An async call that names a run with a budget is refused, and the text says which
// run. The budget is one that an earlier call gave the run.
func TestAnAsyncCallNamesTheRunWithABudget(t *testing.T) {
	up := startBillingUpstream(t)
	srv, _ := maxRunGateway(t, up, maxOptions{})
	body := maxBody("gpt-cheap", "hi", `,"max_tokens":50`, false)
	if w := maxCall(srv, "/v1/chat/completions", body, "x-agentcc-run-id", "night", "x-agentcc-budget-usd", "1.000000"); w.Code != http.StatusOK {
		t.Fatalf("HTTP %d: %s", w.Code, w.Body)
	}
	for _, budget := range [][]string{nil, {"x-agentcc-budget-usd", "1.000000"}} { // from the earlier call, and in this one
		w := maxCall(srv, "/v1/chat/completions", body, append(budget, "x-agentcc-run-id", "night", "x-agentcc-async", "true")...)
		if w.Code != http.StatusPaymentRequired || errorCode(t, w) != "run_budget_unenforceable" || !strings.Contains(w.Body.String(), `run \"night\" has one`) {
			t.Errorf("%v: HTTP %d, want a 402 that names the run: %s", budget, w.Code, w.Body)
		}
	}
	if w := maxCall(srv, "/v1/chat/completions", body, "x-agentcc-run-id", "other", "x-agentcc-async", "true"); w.Code != http.StatusAccepted {
		t.Errorf("a run without a budget: HTTP %d: %s", w.Code, w.Body)
	}
	for i := 0; i < 500 && len(up.calls()) < 2; i++ {
		time.Sleep(10 * time.Millisecond)
	}
	if got := up.calls(); len(got) != 2 {
		t.Errorf("sent %v, want the first call and the job of the other run", got)
	}
}

// A prompt that Claude keeps for one hour costs twice the listed price. A maximum
// counts it at that price, also above a price step and at a price that the
// organization set. What is recorded for the call stays the same.
func TestAnHourInTheCacheStaysUnderTheMaximum(t *testing.T) {
	var hex string
	for _, p := range densePrompts() {
		if p.name == "hex words" {
			hex = p.text + " " // 0.88 tokens for a byte
		}
	}
	const stepped = "claude-sonnet-4-20250514" // calendar:allow a price step at 200,000 tokens, not a model to call
	for _, tc := range []struct {
		name, model string
		repeat      int
		org         *tenant.CustomPricing
		rate        float64 // recorded, per million tokens
	}{
		{"listed price", "claude-haiku-4-5", 4, nil, 2},
		{"below the price step", stepped, 4, nil, 6},
		{"above the price step", stepped, 150, nil, 7.5}, // the step's own cache write
		{"the organization's price", "claude-haiku-4-5", 4, &tenant.CustomPricing{InputPerMTok: 7, OutputPerMTok: 5}, 14},
	} {
		t.Run(tc.name, func(t *testing.T) {
			text := strings.Repeat(hex, tc.repeat)
			tokens := int(float64(len(text)) * 0.88)
			var calls int
			var mu sync.Mutex
			up := answering(t, func(w http.ResponseWriter, _ *http.Request) {
				mu.Lock()
				defer mu.Unlock()
				calls++
				w.Header().Set("Content-Type", "application/json")
				fmt.Fprintf(w, `{"id":"m","type":"message","role":"assistant","model":%q,"content":[{"type":"text","text":"o"}],"stop_reason":"end_turn","usage":{"input_tokens":0,"output_tokens":1,"cache_creation_input_tokens":%d,"cache_creation":{"ephemeral_1h_input_tokens":%d,"ephemeral_5m_input_tokens":0}}}`, tc.model, tokens, tokens)
			})
			org := &tenant.OrgConfig{}
			if tc.org != nil {
				org.CostTracking = &tenant.CostTrackingConfig{Enabled: true, CustomPricing: map[string]*tenant.CustomPricing{tc.model: tc.org}}
			}
			srv, run := maxRunGateway(t, up, maxOptions{cost: true, org: org})
			pc := config.ProviderConfig{BaseURL: up.URL, APIKey: "dummy", Models: []string{tc.model}}
			p, err := anthropic.New("anthropic", pc)
			if err != nil {
				t.Fatal(err)
			}
			srv.handlers.registry.RegisterProvider("anthropic", makersAPI{p, "anthropic"}, pc.Models)
			body := fmt.Sprintf(`{"model":%q,"max_tokens":1,"messages":[{"role":"user","content":[{"type":"text","text":%q,"cache_control":{"type":"ephemeral","ttl":"1h"}}]}]}`, tc.model, text)
			if w := maxCall(srv, "/v1/chat/completions", body, "x-agentcc-run-id", "r"); w.Code != http.StatusOK {
				t.Fatalf("HTTP %d: %s", w.Code, w.Body)
			}
			recorded := run("r").SpentMicros
			if want := float64(tokens) * tc.rate; float64(recorded) < want || float64(recorded) > want+100 {
				t.Fatalf("recorded %d micros for %d tokens, want $%g per million", recorded, tokens, tc.rate)
			}
			for _, share := range []float64{0.6, 0.7, 0.8, 0.9, 0.99} {
				maxCall(srv, "/v1/chat/completions", body, maxCostHdr, usdHeader(share*float64(recorded)/1e6))
				if calls != 1 {
					t.Fatalf("sent with a maximum of %g times what is recorded for it", share)
				}
			}
			if w := maxCall(srv, "/v1/chat/completions", body, maxCostHdr, usdHeader(1.6*float64(recorded)/1e6)); w.Code != http.StatusOK {
				t.Errorf("with 1.6 times that: HTTP %d: %s", w.Code, w.Body)
			}
		})
	}
}

// The prompt that a maximum is checked with is the one that goes out: a value that
// a body hides behind a second key, or behind an escape, is counted or not sent.
func TestTheCheckedPromptIsTheOneThatIsSent(t *testing.T) {
	long := strings.Repeat("0123456789 ", 400)
	for name, messages := range map[string]string{
		"a second text":       `[{"role":"user","content":[{"type":"text","text":"hi","text":"` + long + `"}]}]`,
		"a text before it":    `[{"role":"user","content":[{"type":"text","text":"` + long + `","text":"hi"}]}]`,
		"an escaped key":      `[{"role":"user","content":[{"type":"text","text":"hi","te\u0078t":"` + long + `"}]}]`,
		"a second content":    `[{"role":"user","content":"hi","content":"` + long + `"}]`,
		"a second messages":   `[{"role":"user","content":"hi"}],"messages":[{"role":"user","content":"` + long + `"}]`,
		"a part of no type":   `[{"role":"user","content":[{"text":"` + long + `"}]}]`,
		"a field of the part": `[{"role":"user","content":[{"type":"text","text":"hi","note":"` + long + `"}]}]`,
		"a name":              `[{"role":"user","name":"` + long + `","content":"hi"}]`,
	} {
		for _, path := range []string{"/v1/chat/completions", "/v1/messages"} {
			t.Run(name+path, func(t *testing.T) {
				var mu sync.Mutex
				var sent string
				up := answering(t, func(w http.ResponseWriter, r *http.Request) {
					b, _ := io.ReadAll(r.Body)
					mu.Lock()
					defer mu.Unlock()
					sent = string(b)
					w.WriteHeader(http.StatusBadRequest) // the answer does not matter here
				})
				srv := newMaxGateway(t, up, maxOptions{})
				var checked int64
				srv.handlers.hookObserver = func(hook, _ string, rc *models.RequestContext) {
					if hook == hookRewriteUpstream && rc.Billing.Maximum != nil {
						checked = rc.Billing.Maximum.AttemptMicros
					}
				}
				w := maxCall(srv, path, `{"model":"gpt-cheap","max_tokens":1,"messages":`+messages+`}`, maxCostHdr, "1")
				if sent == "" {
					if w.Code != http.StatusBadRequest {
						t.Fatalf("HTTP %d and nothing sent: %s", w.Code, w.Body)
					}
					return // not a body that the gateway takes
				}
				// These 11 bytes are at least 5 tokens.
				if most := int64(strings.Count(sent, "0123456789") * 5); checked == 0 || checked < most {
					t.Errorf("checked at %d micros, but %d bytes with at least %d tokens of $1 per million went out", checked, len(sent), most)
				}
			})
		}
	}
}

// The same limits on an own key, for one answer and for several.
func TestAHugeLimitOnAnOwnKeyStaysUnderTheMaximum(t *testing.T) {
	for _, n := range []int{1, 2, 128} {
		for _, maxTokens := range []int{2_000_000_000, math.MaxInt64/2 + 1, math.MaxInt64} {
			t.Run(fmt.Sprintf("n=%d/%d", n, maxTokens), func(t *testing.T) {
				up := startBillingUpstream(t)
				srv := newMaxGateway(t, up, maxOptions{})
				w := maxCall(srv, "/v1/chat/completions", maxBody("gpt-cheap", "hi", fmt.Sprintf(`,"n":%d,"max_tokens":%d`, n, maxTokens), false), maxCostHdr, "0.500000")
				var limit int
				if sent := up.calls(); len(sent) != 1 {
					t.Fatalf("HTTP %d, sent %v, want one call: %s", w.Code, sent, w.Body)
				} else if _, err := fmt.Sscanf(sent[0], "gpt-cheap %d", &limit); err != nil {
					t.Fatal(err)
				}
				cost := float64(limit) * float64(n) * maxPrice["gpt-cheap"][1] / 1e6
				t.Logf("limit %d, %d answers cost $%.4f", limit, n, cost)
				if limit < 256 || cost > 0.5 || cost < 0.45 {
					t.Errorf("limit %d: %d answers cost $%.4f, want just under the maximum of $0.50", limit, n, cost)
				}
			})
		}
	}
}

// The organization's limit for a call holds for each attempt on an own key, by the
// estimate, also beside a maximum of the caller or a budget of the run: the lower one
// counts. An attempt that it lowers or refuses does not change the next one.
func TestTheOrgsLimitHoldsForAFallbackOnAnOwnKey(t *testing.T) {
	const whole, lower = "whole", "lower"
	run := func(usd string) []string {
		return []string{"x-agentcc-run-id", "r", "x-agentcc-budget-usd", usd}
	}
	bothShapes(t, func(t *testing.T, stream bool) {
		for _, tc := range []struct {
			name    string
			org     float64
			headers []string // the other limits
			to      []string // the fallbacks of gpt-cheap
			retries int
			want    []string // each call that is sent, with the caller's limit of 2,000 or a lower one
		}{
			{"a dearer model gets a lower limit", 0.02, nil, []string{"gpt-dear"}, 0, []string{"gpt-cheap whole", "gpt-dear lower"}},
			{"a dearer model that cannot fit is skipped", 0.0085, nil, []string{"gpt-dearest"}, 0, []string{"gpt-cheap whole"}},
			{"a model without a price is skipped", 0.02, nil, []string{"gpt-unlisted"}, 0, []string{"gpt-cheap whole"}},
			{"a retry of a lowered fallback is lowered too", 0.02, nil, []string{"gpt-dear"}, 1, []string{"gpt-cheap whole", "gpt-cheap whole", "gpt-dear lower", "gpt-dear lower"}},
			{"a cheaper model after a lowered one", 0.02, nil, []string{"gpt-dear", "gpt-same"}, 0, []string{"gpt-cheap whole", "gpt-dear lower", "gpt-same whole"}},
			{"a cheaper model after a skipped one", 0.0085, nil, []string{"gpt-dearest", "gpt-same"}, 0, []string{"gpt-cheap whole", "gpt-same whole"}},
			{"room under the caller's maximum, not under this one", 0.02, []string{maxCostHdr, "1"}, []string{"gpt-dear"}, 0, []string{"gpt-cheap whole", "gpt-dear lower"}},
			{"room in the run, not under this one", 0.02, run("1"), []string{"gpt-dear"}, 0, []string{"gpt-cheap whole", "gpt-dear lower"}},
			{"lowered for the caller, skipped for this one", 0.0085, []string{maxCostHdr, "0.1"}, []string{"gpt-dearest", "gpt-same"}, 0, []string{"gpt-cheap whole", "gpt-same whole"}},
		} {
			t.Run(tc.name, func(t *testing.T) {
				up := startBillingUpstream(t)
				last := tc.to[len(tc.to)-1]
				for _, model := range append([]string{"gpt-cheap"}, tc.to...) {
					if model != last || tc.retries > 0 { // the last one answers
						up.fail.Store(model, http.StatusTooManyRequests)
					}
				}
				org := &tenant.OrgConfig{ManagedModels: &tenant.ManagedModelsConfig{MaxCallCostUSD: &tc.org}}
				srv, _ := maxRunGateway(t, up, maxOptions{fallbacks: map[string][]string{"gpt-cheap": tc.to}, retries: tc.retries, org: org})
				w := maxCall(srv, "/v1/chat/completions", maxBody("gpt-cheap", "hi", `,"max_tokens":2000`, stream), tc.headers...)
				sent := up.calls()
				t.Logf("HTTP %d, sent %v, header %q", w.Code, sent, w.Header().Get(clampedHeader))
				got, limit := make([]string, len(sent)), 0
				for i, call := range sent {
					var model string
					_, _ = fmt.Sscanf(call, "%s %d", &model, &limit)
					got[i] = model + " " + whole
					if limit != 2_000 {
						got[i] = model + " " + lower
					}
					if limit < 256 || limit > 2_000 {
						t.Errorf("sent %q, want a limit of 256 to 2000", call)
					}
				}
				if fmt.Sprint(got) != fmt.Sprint(tc.want) {
					t.Errorf("sent %v, want %v", sent, tc.want)
				}
				named := ""
				if limit != 2_000 {
					named = fmt.Sprint(limit)
				}
				if header := w.Header().Get(clampedHeader); w.Code == http.StatusOK && header != named {
					t.Errorf("header %q, want %q: the limit that was sent last", header, named)
				}
			})
		}
	})
}

// A run counts an attempt without an answer at the limit that was sent, also when the
// organization's limit lowered it after the check of the run.
func TestARunCountsAFallbackAtTheLimitThatWasSent(t *testing.T) {
	bothShapes(t, func(t *testing.T, stream bool) {
		up, usd := startBillingUpstream(t), 0.02
		up.fail.Store("gpt-cheap", http.StatusTooManyRequests)
		up.fail.Store("gpt-dear", hangUp)
		org := &tenant.OrgConfig{ManagedModels: &tenant.ManagedModelsConfig{MaxCallCostUSD: &usd}}
		srv, run := maxRunGateway(t, up, maxOptions{fallbacks: map[string][]string{"gpt-cheap": {"gpt-dear"}}, org: org})
		maxCall(srv, "/v1/chat/completions", maxBody("gpt-cheap", "hi", `,"max_tokens":2000`, stream), "x-agentcc-run-id", "r", "x-agentcc-budget-usd", "1")
		st := run("r")
		t.Logf("sent %v, run %+v", up.calls(), st)
		if most := int64(25_000); st.SpentMicros == 0 || st.SpentMicros > most || st.HeldMicros != 0 { // 998 tokens at $20 per million, and the prompt
			t.Errorf("the run counts %d micros and holds %d, want at most %d and nothing held", st.SpentMicros, st.HeldMicros, most)
		}
	})
}

// An answer without a usage counts in its run at what the call was held for or, when
// that is more, at what the attempt that gave it would be held for: the most that it can
// cost in a run with a budget, else the estimate. A fallback that is refused counts nothing.
func TestARunCountsADearerFallbackWithoutAUsage(t *testing.T) {
	budget := []string{"x-agentcc-budget-usd", "1"}
	bothShapes(t, func(t *testing.T, stream bool) {
		for _, tc := range []struct {
			name        string
			org         float64 // the organization's limit for a call, 0 for none
			headers     []string
			models      []string // all but the last one fail
			least, most int64    // 2,000 tokens at $20 or $4 per million, and the prompt
		}{
			{"a budget, a dearer fallback", 0, budget, []string{"gpt-cheap", "gpt-dear"}, 42_000, 44_000},
			{"a budget, a fallback at the same price", 0, budget, []string{"gpt-cheap", "gpt-same"}, 8_500, 8_800},
			{"a budget, a cheaper fallback", 0, budget, []string{"gpt-dear", "gpt-cheap"}, 42_000, 44_000},
			{"a budget and the organization's limit", 0.05, budget, []string{"gpt-cheap", "gpt-dear"}, 42_000, 44_000},
			{"only the organization's limit, a dearer fallback", 0.05, nil, []string{"gpt-cheap", "gpt-dear"}, 40_000, 40_100},
			{"only the organization's limit, a fallback that it lowers", 0.02, nil, []string{"gpt-cheap", "gpt-dear"}, 19_900, 20_000},
			{"a maximum of the caller, no fallback", 0, []string{maxCostHdr, "1"}, []string{"gpt-cheap"}, 8_000, 8_100},
			{"a maximum of the caller, a dearer fallback", 0, []string{maxCostHdr, "1"}, []string{"gpt-cheap", "gpt-dear"}, 40_000, 40_100},
			{"a dear fallback of a model without a price", 0.05, nil, []string{"gpt-unlisted", "gpt-dear"}, 40_000, 40_100},
			{"a refused fallback, then one at the same price", 0.0085, nil, []string{"gpt-cheap", "gpt-dearest", "gpt-same"}, 8_000, 8_100},
		} {
			t.Run(tc.name, func(t *testing.T) {
				up, first, last := startBillingUpstream(t), tc.models[0], len(tc.models)-1
				for _, model := range tc.models[:last] {
					up.fail.Store(model, http.StatusTooManyRequests)
				}
				up.noUsage.Store(true)
				org := &tenant.OrgConfig{}
				if tc.org > 0 {
					org.ManagedModels = &tenant.ManagedModelsConfig{MaxCallCostUSD: &tc.org}
				}
				srv, run := maxRunGateway(t, up, maxOptions{fallbacks: map[string][]string{first: tc.models[1:]}, cost: true, org: org, unpriced: first == "gpt-unlisted"})
				w := maxCall(srv, "/v1/chat/completions", maxBody(first, "hi", `,"max_tokens":2000`, stream), append([]string{"x-agentcc-run-id", "r"}, tc.headers...)...)
				st := run("r")
				t.Logf("sent %v, the run counts %d micros", up.calls(), st.SpentMicros)
				if w.Code != http.StatusOK || st.SpentMicros < tc.least || st.SpentMicros > tc.most || st.HeldMicros != 0 {
					t.Errorf("HTTP %d, run %+v, want %d to %d micros spent and nothing held", w.Code, st, tc.least, tc.most)
				}
			})
		}
	})
}

// An answer without a usage counts in its run beside an earlier attempt that was lost,
// each at the most that it can have cost. One that reported its usage counts at its price,
// and one that ended with a status at nothing. The run never counts more than it held.
func TestARunCountsAnAnswerWithoutAUsageAfterALostAttempt(t *testing.T) {
	budget := func(usd string) []string { return []string{"x-agentcc-budget-usd", usd} }
	maximum := []string{maxCostHdr, "1"}
	bothShapes(t, func(t *testing.T, stream bool) {
		for _, tc := range []struct {
			name        string
			org         float64 // the organization's limit for a call, 0 for none
			headers     []string
			models      []string // the first is lost, the last answers, any other ends with a status
			usage       bool
			least, most int64 // 2,000 tokens at $20 or $4 per million, and the prompt
		}{
			{"only the organization's limit", 0.05, nil, []string{"gpt-cheap", "gpt-dear"}, false, 40_000, 40_100},
			{"a maximum of the caller", 0, maximum, []string{"gpt-cheap", "gpt-dear"}, false, 51_500, 52_000},
			{"a budget", 0, budget("1"), []string{"gpt-cheap", "gpt-dear"}, false, 51_500, 52_000},
			{"a dear one lost, then a cheap one", 0, budget("1"), []string{"gpt-dear", "gpt-cheap"}, false, 51_500, 52_000},
			{"a budget that the call nearly fills", 0, budget("0.052"), []string{"gpt-cheap", "gpt-dear"}, false, 51_500, 52_000},
			{"a budget with less room", 0, budget("0.03"), []string{"gpt-cheap", "gpt-dear"}, false, 29_900, 30_000},
			{"a status between them", 0, budget("1"), []string{"gpt-cheap", "gpt-dear", "gpt-same"}, false, 17_100, 17_400},
			{"a fallback that is refused between them", 0, []string{maxCostHdr, "0.0180"}, []string{"gpt-cheap", "gpt-dearest", "gpt-same"}, false, 17_100, 17_400},
			{"an answer with a usage", 0, budget("1"), []string{"gpt-cheap", "gpt-dear"}, true, 48_900, 49_100},
		} {
			t.Run(tc.name, func(t *testing.T) {
				up, last := startBillingUpstream(t), len(tc.models)-1
				up.fail.Store(tc.models[0], hangUp)
				for _, model := range tc.models[1:last] {
					up.fail.Store(model, http.StatusTooManyRequests)
				}
				up.noUsage.Store(!tc.usage)
				org := &tenant.OrgConfig{}
				if tc.org > 0 {
					org.ManagedModels = &tenant.ManagedModelsConfig{MaxCallCostUSD: &tc.org}
				}
				srv, run := maxRunGateway(t, up, maxOptions{fallbacks: map[string][]string{tc.models[0]: tc.models[1:]}, cost: true, org: org})
				w := maxCall(srv, "/v1/chat/completions", maxBody(tc.models[0], "hi", `,"max_tokens":2000`, stream), append([]string{"x-agentcc-run-id", "r"}, tc.headers...)...)
				st := run("r")
				t.Logf("sent %v, the run counts %d micros", up.calls(), st.SpentMicros)
				if w.Code != http.StatusOK || st.SpentMicros < tc.least || st.SpentMicros > tc.most || st.HeldMicros != 0 {
					t.Errorf("HTTP %d, run %+v, want %d to %d micros spent and nothing held", w.Code, st, tc.least, tc.most)
				}
			})
		}
	})
}

// A fallback on an own key is checked at the price of the name that is sent, also when
// the chain names it in another way or when its name without the maker has no price.
func TestAFallbackIsCheckedUnderTheNameThatIsSent(t *testing.T) {
	limit := 0.03
	bothShapes(t, func(t *testing.T, stream bool) {
		for _, tc := range []struct{ name, to, sent string }{
			{"a name with its maker", "maker/spare", "maker/spare"},
			{"an alias", "gpt-unlisted", "gpt-dear"},
			{"a name with its provider", "openai/gpt-dear", "gpt-dear"}, // the provider lists it so
		} {
			for _, by := range []struct {
				name    string
				org     *tenant.ManagedModelsConfig
				headers []string
			}{
				{"the organization's limit", &tenant.ManagedModelsConfig{MaxCallCostUSD: &limit}, nil},
				{"a maximum of the caller", nil, []string{maxCostHdr, "0.03"}},
				{"a budget", nil, []string{"x-agentcc-run-id", "r", "x-agentcc-budget-usd", "0.03"}},
			} {
				t.Run(tc.name+"/"+by.name, func(t *testing.T) {
					up := startBillingUpstream(t)
					up.fail.Store("gpt-cheap", http.StatusTooManyRequests)
					o := maxOptions{fallbacks: map[string][]string{"gpt-cheap": {tc.to}}, cost: true, org: &tenant.OrgConfig{ManagedModels: by.org}}
					if tc.name == "an alias" {
						o.alias = tc.to
					}
					srv, _ := maxRunGateway(t, up, o)
					w := maxCall(srv, "/v1/chat/completions", maxBody("gpt-cheap", "hi", `,"max_tokens":2000`, stream), by.headers...)
					sent, model, output := up.calls(), "", 0
					if len(sent) == 2 {
						_, _ = fmt.Sscanf(sent[1], "%s %d", &model, &output)
					}
					t.Logf("HTTP %d, sent %v", w.Code, sent)
					if w.Code != http.StatusOK || model != tc.sent || output < 1_200 || output > 1_500 { // $0.03 at $20 per million, less the prompt
						t.Errorf("HTTP %d, sent %v, want %s with a limit under 1,500: %s", w.Code, sent, tc.sent, w.Body)
					}
				})
			}
		}
	})
}
