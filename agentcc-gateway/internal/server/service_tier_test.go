package server

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"math"
	"net/http"
	"net/http/httptest"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	costplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cost"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

type recordedCost struct{ cost string }

func (c *recordedCost) Name() string  { return "recorded_cost" }
func (c *recordedCost) Priority() int { return 900 }
func (c *recordedCost) ProcessRequest(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}
func (c *recordedCost) ProcessResponse(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	c.cost = rc.Metadata["cost"]
	return pipeline.ResultContinue()
}

const (
	tierOpenAI    = "gpt-5.6-sol"
	tierAnthropic = "claude-opus-5-5"
)

// answeredCost is the recorded cost, in USD, of a call to path with body that the
// provider answers with answer.
func answeredCost(t *testing.T, path, body, answer string) float64 {
	t.Helper()
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		w.Header().Set("Content-Type", "application/json")
		if strings.HasPrefix(answer, "data:") || strings.HasPrefix(answer, "event:") {
			w.Header().Set("Content-Type", "text/event-stream")
		}
		_, _ = io.WriteString(w, answer)
	}))
	defer up.Close()
	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{Name: "a", Key: attemptsKey, Owner: "t", Metadata: map[string]string{"org_id": "o"}}}
	cfg.Providers["openai"] = config.ProviderConfig{BaseURL: up.URL, APIKey: "dummy", APIFormat: "openai", Models: []string{tierOpenAI}}
	cfg.Providers["anthropic"] = config.ProviderConfig{BaseURL: up.URL, APIKey: "dummy", APIFormat: "anthropic", Models: []string{tierAnthropic}}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	var mdb atomic.Pointer[modeldb.ModelDB]
	mdb.Store(modeldb.New(modeldb.BundledModels, nil))
	keys, orgs, recorded := auth.NewKeyStore(cfg.Auth), tenant.NewStore(), &recordedCost{}
	orgs.Set("o", &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{
		"openai":    {Enabled: true, APIKey: "own", Models: []string{tierOpenAI}},
		"anthropic": {Enabled: true, APIKey: "own", Models: []string{tierAnthropic}},
	}})
	srv := New(cfg, "", registry, pipeline.NewEngine(authplugin.New(keys, true), costplugin.New(true, mdb.Load, orgs, nil), recorded), keys, nil, nil, nil, &mdb, orgs, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)
	req := httptest.NewRequest(http.MethodPost, path, strings.NewReader(body))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+attemptsKey)
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, req)
	usd, err := strconv.ParseFloat(recorded.cost, 64)
	if err != nil {
		t.Fatalf("%s: HTTP %d with cost %q: %.400s", path, w.Code, recorded.cost, w.Body.String())
	}
	if sent := w.Header().Get("x-agentcc-cost"); sent != "" && sent != recorded.cost {
		t.Errorf("%s: the header says $%s, the log $%s", path, sent, recorded.cost)
	}
	return usd
}

// A call is recorded at the price of the service tier that its answer names, on every
// route and also when a stream ends early. The request's own tier decides nothing.
func TestCostFollowsTheServiceTierOfTheAnswer(t *testing.T) {
	text := strings.Repeat("word ", 40_000)
	chunk := func(tier, delta, rest string) string {
		return `data: {"id":"c1","object":"chat.completion.chunk","created":1,"model":"` + tierOpenAI + `",` + tier + `"choices":[` + delta + `]` + rest + "}\n\n"
	}
	named := func(tier string) string { return `"service_tier":"` + tier + `",` }
	delta := `{"index":0,"delta":{"content":"` + text + `"},"finish_reason":null}`
	stop := `{"index":0,"delta":{},"finish_reason":"stop"}`
	const used = `,"usage":{"prompt_tokens":100000,"completion_tokens":10000,"total_tokens":110000}`
	response := func(status, tier, usage string) string {
		return `{"id":"resp_1","object":"response","created_at":1,"status":"` + status + `","model":"` + tierOpenAI + `",` + tier +
			`"output":[{"type":"message","id":"m1","role":"assistant","status":"completed","content":[{"type":"output_text","text":"ok","annotations":[]}]}]` + usage + `}`
	}
	const responseUsed = `,"usage":{"input_tokens":100000,"output_tokens":10000,"total_tokens":110000}`
	event := func(name, data string) string { return "event: " + name + "\ndata: " + data + "\n\n" }
	lifecycle := func(name, tier, usage string) string {
		return event("response."+name, `{"type":"response.`+name+`","response":`+response(strings.Replace(name, "created", "in_progress", 1), tier, usage)+`}`)
	}
	textDelta := event("response.output_text.delta", `{"type":"response.output_text.delta","item_id":"m1","output_index":0,"content_index":0,"delta":"`+text+`"}`)
	message := func(tier string) string {
		return `{"id":"m1","type":"message","role":"assistant","model":"` + tierAnthropic + `","content":[{"type":"text","text":"ok"}],"stop_reason":"end_turn","usage":{` + tier + `"input_tokens":100000,"output_tokens":10000}}`
	}
	start := func(tier string) string {
		return event("message_start", `{"type":"message_start","message":{"id":"m1","type":"message","role":"assistant","model":"`+tierAnthropic+`","content":[],"usage":{`+tier+`"input_tokens":100000,"output_tokens":1}}}`) +
			event("content_block_start", `{"type":"content_block_start","index":0,"content_block":{"type":"text","text":""}}`) +
			event("content_block_delta", `{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"`+text+`"}}`)
	}
	end := func(tier string) string {
		return event("content_block_stop", `{"type":"content_block_stop","index":0}`) +
			event("message_delta", `{"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{`+tier+`"output_tokens":10000}}`) +
			event("message_stop", `{"type":"message_stop"}`)
	}
	const (
		chat, responses, messages = "/v1/chat/completions", "/v1/responses", "/v1/messages"
		prompt                    = `"messages":[{"role":"user","content":"hi"}]`
		input                     = `"input":"hi"`
	)
	openaiBody := func(more string) string { return `{"model":"` + tierOpenAI + `",` + more + `}` }
	anthropicBody := func(more string) string {
		return `{"model":"` + tierAnthropic + `","max_tokens":20000,` + more + prompt + `}`
	}
	const fast, us = `"speed":"fast",`, `"inference_geo":"us",`

	for _, tc := range []struct {
		name, path, body string
		answer           string
		listed           string // the same answer at the listed price
		factor           float64
	}{
		{"chat, priority", chat, openaiBody(prompt),
			`{"id":"c1","object":"chat.completion","created":1,"model":"` + tierOpenAI + `","service_tier":"priority","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}]` + used + `}`,
			`{"id":"c1","object":"chat.completion","created":1,"model":"` + tierOpenAI + `","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}]` + used + `}`, 2},
		{"chat, asked for priority and served at default", chat, openaiBody(`"service_tier":"priority",` + prompt),
			`{"id":"c1","object":"chat.completion","created":1,"model":"` + tierOpenAI + `","service_tier":"default","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}]` + used + `}`,
			`{"id":"c1","object":"chat.completion","created":1,"model":"` + tierOpenAI + `","choices":[{"index":0,"message":{"role":"assistant","content":"ok"},"finish_reason":"stop"}]` + used + `}`, 1},
		{"chat stream, flex", chat, openaiBody(`"stream":true,` + prompt),
			chunk(named("flex"), delta, "") + chunk(named("flex"), stop, "") + chunk("", "", used) + "data: [DONE]\n\n",
			chunk("", delta, "") + chunk("", stop, "") + chunk("", "", used) + "data: [DONE]\n\n", 0.5},
		{"chat stream, moved to default", chat, openaiBody(`"stream":true,` + prompt),
			chunk(named("priority"), delta, "") + chunk(named("default"), stop, "") + chunk("", "", used) + "data: [DONE]\n\n",
			chunk("", delta, "") + chunk("", stop, "") + chunk("", "", used) + "data: [DONE]\n\n", 1},
		{"chat stream, cut", chat, openaiBody(`"stream":true,` + prompt),
			chunk(named("priority"), delta, ""), chunk("", delta, ""), 2},
		{"completions stream, priority", "/v1/completions", openaiBody(`"stream":true,"prompt":"hi"`),
			chunk(named("priority"), delta, "") + chunk("", stop, "") + chunk("", "", used) + "data: [DONE]\n\n",
			chunk("", delta, "") + chunk("", stop, "") + chunk("", "", used) + "data: [DONE]\n\n", 2},
		{"messages to OpenAI, stream", messages, openaiBody(`"max_tokens":20000,"stream":true,` + prompt),
			chunk(named("priority"), delta, "") + chunk("", stop, "") + chunk("", "", used) + "data: [DONE]\n\n",
			chunk("", delta, "") + chunk("", stop, "") + chunk("", "", used) + "data: [DONE]\n\n", 2},
		{"responses, flex", responses, openaiBody(input),
			response("completed", named("flex"), responseUsed), response("completed", "", responseUsed), 0.5},
		{"responses stream, priority", responses, openaiBody(`"stream":true,` + input),
			lifecycle("created", named("auto"), "") + textDelta + lifecycle("completed", named("priority"), responseUsed),
			lifecycle("created", "", "") + textDelta + lifecycle("completed", "", responseUsed), 2},
		{"responses stream, moved to default", responses, openaiBody(`"stream":true,` + input),
			lifecycle("created", named("priority"), "") + textDelta + lifecycle("completed", named("default"), responseUsed),
			lifecycle("created", "", "") + textDelta + lifecycle("completed", "", responseUsed), 1},
		{"responses stream, cut", responses, openaiBody(`"stream":true,` + input),
			lifecycle("created", named("priority"), "") + textDelta, lifecycle("created", "", "") + textDelta, 2},
		{"responses stream, ended without usage at default", responses, openaiBody(`"stream":true,` + input),
			lifecycle("created", named("priority"), "") + textDelta + lifecycle("incomplete", named("default"), ""),
			lifecycle("created", "", "") + textDelta + lifecycle("incomplete", "", ""), 1},
		{"messages, fast", messages, anthropicBody(""), message(fast), message(""), 2},
		{"messages, fast in the US", messages, anthropicBody(""), message(fast + us), message(""), 2.2},
		{"messages, reserved capacity", messages, anthropicBody(""), message(`"service_tier":"priority",`), message(""), 1},
		{"messages stream, in the US", messages, anthropicBody(`"stream":true,`), start(us) + end(""), start("") + end(""), 1.1},
		{"messages stream, fast at its end", messages, anthropicBody(`"stream":true,`), start(us) + end(fast), start("") + end(""), 2.2},
		{"messages stream, a null at its end", messages, anthropicBody(`"stream":true,`), start(fast) + end(`"speed":null,`), start("") + end(""), 2},
		{"chat to Anthropic, a null at its end", chat, anthropicBody(`"stream":true,`), start(fast) + end(`"speed":null,`), start("") + end(""), 2},
		{"messages stream, cut", messages, anthropicBody(`"stream":true,`), start(fast), start(""), 2},
		{"chat to Anthropic, fast", chat, anthropicBody(""), message(fast), message(""), 2},
		{"chat to Anthropic, stream", chat, anthropicBody(`"stream":true,`), start(fast) + end(""), start("") + end(""), 2},
		{"chat to Anthropic, cut", chat, anthropicBody(`"stream":true,`), start(fast), start(""), 2},
	} {
		t.Run(tc.name, func(t *testing.T) {
			listed := answeredCost(t, tc.path, tc.body, tc.listed)
			if listed < 0.05 {
				t.Fatalf("the listed price is only $%g", listed)
			}
			if got, want := answeredCost(t, tc.path, tc.body, tc.answer), tc.factor*listed; math.Abs(got-want) > 3e-6 {
				t.Errorf("costs $%.6f, want %s of $%.6f", got, fmt.Sprintf("%g times", tc.factor), listed)
			}
		})
	}
}

// A background answer costs what the same answer costs at once: at its service tier for
// an ordinary key, and at the listed price for the platform's own work.
func TestBackgroundCostFollowsTheServiceTierOfTheAnswer(t *testing.T) {
	const atPriority = 0.01275 // costUsage at gpt-4o's priority prices
	for name, tc := range map[string]struct {
		metadata map[string]string
		want     float64
	}{
		"ordinary key":        {nil, atPriority},
		"platform's own work": {map[string]string{"auth_platform_byok": "true"}, costOfAnswer},
	} {
		t.Run(name, func(t *testing.T) {
			g := newCostGateways(t, "memory", ownProvider(backgroundOrgKey, nil))
			metadata := map[string]string{"org_id": "alpha"}
			for k, v := range tc.metadata {
				metadata[k] = v
			}
			_, g.payer[g.a] = g.a.keyStore.Create("tiered", "owner", nil, nil, metadata)
			answer := costAnswer("resp_bg", "completed", "the answer", costUsage)
			g.up.set(strings.Replace(answer, `"object"`, `"service_tier":"priority","object"`, 1), nil)
			g.create(g.a, `,"background":true`)
			g.get(g.a, http.StatusOK, "the answer")
			entries := g.logged()
			if len(entries) != 2 || entries[1]["cost"] != tc.want {
				t.Fatalf("logged %v, want a cost of %v", entries, tc.want)
			}
			if counted, _ := g.tracker.GetSpend("org", ""); math.Abs(counted-tc.want) > 1e-9 {
				t.Errorf("the budget counted %v, want %v", counted, tc.want)
			}
		})
	}
}

// An attempt that failed after it used tokens keeps the tier that its own answer named.
func TestAFailedAttemptKeepsItsServiceTier(t *testing.T) {
	usage := func(tier string) *models.Usage {
		u := models.Usage{PromptTokens: 100, CompletionTokens: 10, ServiceTier: tier}
		return &u
	}
	chunks, errs := make(chan models.StreamChunk, 2), make(chan error, 1)
	chunks <- models.StreamChunk{Model: tierOpenAI, Extra: map[string]json.RawMessage{"service_tier": json.RawMessage(`"flex"`)}}
	chunks <- models.StreamChunk{Model: tierOpenAI, Usage: usage("")}
	close(chunks)
	errs <- models.ErrUpstreamProvider(http.StatusBadGateway, "failed before output")
	pending, _, err := waitForManagedStreamStart(context.Background(), chunks, errs, false)
	if err == nil || pending == nil {
		t.Fatalf("the stream started: %v", err)
	}

	failed := models.ErrUpstreamProvider(http.StatusBadGateway, "failed")
	failed.BillingEvidence = &models.ProviderBillingEvidence{Usage: usage("priority")}
	h := &Handlers{}
	for name, tc := range map[string]struct {
		resp  any
		usage *models.Usage
		err   error
		want  string
	}{
		"a stream that failed before output": {pending, pending.Usage, err, "flex"},
		"an answer":                          {&models.ChatCompletionResponse{ServiceTier: "flex"}, usage(""), nil, "flex"},
		"an error with usage":                {nil, nil, failed, "priority"},
		"no answer":                          {nil, usage(""), failed, "priority"},
	} {
		rc := &models.RequestContext{Metadata: map[string]string{}}
		_, finish := h.beginAttempt(context.Background(), rc, models.AttemptPrimary, "", "openai", tierOpenAI, models.CredentialBYOK)
		finish(tc.resp, tc.usage, tc.err)
		attempts := rc.AttemptsSnapshot()
		if len(attempts) != 1 || attempts[0].Usage == nil || attempts[0].Usage.ServiceTier != tc.want {
			t.Errorf("%s: attempts %+v, want one at %s", name, attempts, tc.want)
		}
	}

	streamed := streamedOutput{tier: "priority"}
	streamed.nameTier(nil)
	streamed.nameTier(usage(""))
	if got := streamed.atTier(usage("")).ServiceTier; got != "priority" {
		t.Errorf("an error without a tier changed it to %q", got)
	}
	streamed.nameTier(usage("default"))
	if got := streamed.atTier(usage("priority")).ServiceTier; got != "default" {
		t.Errorf("the stream counts at %q, want the tier of its end", got)
	}
}
