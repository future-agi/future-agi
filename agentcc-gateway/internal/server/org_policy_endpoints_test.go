package server

import (
	"context"
	_ "embed"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/routing/eligibility"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const (
	orgPolicyOrg      = "org-policy"
	orgPolicyKey      = "fixture-policy-key"
	orgPolicyModel    = "policy-model"
	orgPolicyProvider = "native"
)

// orgPolicyRule is one organization rule. refuse sets up the org so that the
// rule refuses its provider, allow so that the same rule lets it serve.
type orgPolicyRule struct {
	name, reason, message string
	refuse, allow         func(*tenant.RoutingConfig, *tenant.ProviderConfig)
}

func orgPolicyRules() []orgPolicyRule {
	type (
		routing  = tenant.RoutingConfig
		provider = tenant.ProviderConfig
	)
	lock := func(allowed, denied []string) func(*routing, *provider) {
		return func(r *routing, _ *provider) {
			r.ProviderLock = &tenant.ProviderLockConfig{Enabled: true, AllowedProviders: allowed, DenyProviders: denied}
		}
	}
	data := func(policy tenant.DataPolicyConfig, attested bool) func(*routing, *provider) {
		return func(r *routing, p *provider) {
			r.DataPolicy = &policy
			p.ZDRAttested, p.DataRegion = attested, "us"
		}
	}
	return []orgPolicyRule{
		{"deny_providers", eligibility.CodeOrgProviderDenied, "your organization's provider lock does not allow provider " + orgPolicyProvider,
			lock(nil, []string{orgPolicyProvider}), lock(nil, []string{"other"})},
		{"allowed_providers", eligibility.CodeOrgProviderDenied, "your organization's provider lock does not allow provider " + orgPolicyProvider,
			lock([]string{"other"}, nil), lock([]string{orgPolicyProvider}, nil)},
		{"zdr", eligibility.CodeDataPolicyZDR, "provider " + orgPolicyProvider + " is not attested ZDR",
			data(tenant.DataPolicyConfig{ZDR: true}, false), data(tenant.DataPolicyConfig{ZDR: true}, true)},
		{"data_collection", eligibility.CodeDataPolicyCollection, "provider " + orgPolicyProvider + " is not attested",
			data(tenant.DataPolicyConfig{DataCollection: "deny"}, false), data(tenant.DataPolicyConfig{DataCollection: "deny"}, true)},
		{"allowed_regions", eligibility.CodeRegionNotAllowed, "provider " + orgPolicyProvider + "'s data region is not in an allowed region",
			data(tenant.DataPolicyConfig{AllowedRegions: []string{"eu"}}, false), data(tenant.DataPolicyConfig{AllowedRegions: []string{"us"}}, false)},
	}
}

// orgPolicyEndpoint is one call of an endpoint the org's rules hold on.
type orgPolicyEndpoint struct {
	name   string
	route  string // its row in testdata/org-policy-route-inventory.txt
	path   string
	body   string
	form   bool   // body is the multipart audio form
	format string // the provider's api_format; "" is openai
	errors string // the error format; "" is OpenAI's
	// unserved is the status of an allowed call that no provider can serve.
	unserved int
}

func orgPolicyEndpoints() []orgPolicyEndpoint {
	const (
		m         = `{"model":"` + orgPolicyModel + `",`
		gemini    = `{"contents":[{"role":"user","parts":[{"text":"hello"}]}]}`
		v1beta    = "POST /v1beta/models/{model_action}"
		qualified = "POST /v1beta/models/{provider}/{model_action}"
	)
	return []orgPolicyEndpoint{
		{name: "chat", route: "POST /v1/chat/completions", body: m + `"messages":[{"role":"user","content":"hello"}]}`},
		{name: "messages", route: "POST /v1/messages", body: m + `"max_tokens":5,"messages":[{"role":"user","content":"hello"}]}`, errors: "anthropic"},
		{name: "messages_count_tokens", route: "POST /v1/messages/count_tokens", body: m + `"messages":[{"role":"user","content":"hello"}]}`, format: "anthropic", errors: "anthropic"},
		{name: "responses", route: "POST /v1/responses", body: m + `"input":"hello"}`},
		{name: "responses_stream", route: "POST /v1/responses", body: m + `"input":"hello","stream":true}`},
		{name: "completions", route: "POST /v1/completions", body: m + `"prompt":"hello"}`},
		{name: "completions_stream", route: "POST /v1/completions", body: m + `"prompt":"hello","stream":true}`},
		{name: "embeddings", route: "POST /v1/embeddings", body: m + `"input":"hello"}`},
		{name: "images", route: "POST /v1/images/generations", body: m + `"prompt":"hello"}`},
		{name: "speech", route: "POST /v1/audio/speech", body: m + `"input":"hello","voice":"alloy"}`},
		{name: "speech_stream", route: "POST /v1/audio/speech/stream", body: m + `"input":"hello","voice":"alloy"}`},
		{name: "transcriptions", route: "POST /v1/audio/transcriptions", form: true},
		{name: "translations", route: "POST /v1/audio/translations", form: true},
		{name: "rerank", route: "POST /v1/rerank", body: m + `"query":"q","documents":["a","b"]}`, format: "cohere"},
		{name: "ocr", route: "POST /v1/ocr", body: m + `"document":{"type":"document_url","document_url":"https://example.com/a.pdf"}}`},
		// No provider adapter serves search today, so an allowed call ends in 501.
		{name: "search", route: "POST /v1/search", body: `{"search_provider":"` + orgPolicyModel + `","query":"hello"}`, unserved: http.StatusNotImplemented},
		{name: "gemini_generate", route: v1beta, path: "/v1beta/models/" + orgPolicyModel + ":generateContent", body: gemini, format: "gemini", errors: "google"},
		{name: "gemini_stream", route: v1beta, path: "/v1beta/models/" + orgPolicyModel + ":streamGenerateContent", body: gemini, format: "gemini", errors: "google"},
		{name: "gemini_count_tokens", route: v1beta, path: "/v1beta/models/" + orgPolicyModel + ":countTokens", body: gemini, format: "gemini", errors: "google"},
		{name: "gemini_embed", route: v1beta, path: "/v1beta/models/" + orgPolicyModel + ":embedContent", body: `{"content":{"parts":[{"text":"hello"}]}}`, format: "gemini", errors: "google"},
		{name: "gemini_qualified", route: qualified, path: "/v1beta/models/" + orgPolicyProvider + "/" + orgPolicyModel + ":generateContent", body: gemini, format: "gemini", errors: "google"},
	}
}

// orgPolicyGateway is a gateway whose one org serves orgPolicyModel on its own
// key from its provider orgPolicyProvider. calls counts the model calls.
func orgPolicyGateway(t *testing.T, format string, setUp func(*tenant.RoutingConfig, *tenant.ProviderConfig)) (*Server, *atomic.Int32) {
	t.Helper()
	calls := new(atomic.Int32)
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			w.Header().Set("Content-Type", "application/json")
			_, _ = io.WriteString(w, `{"object":"list","data":[]}`)
			return
		}
		calls.Add(1)
		path, model, stream := okRequestModel(r)
		switch {
		case path == "/v1/responses" && stream:
			w.Header().Set("Content-Type", "text/event-stream")
			fmt.Fprintf(w, "event: response.completed\ndata: {\"type\":\"response.completed\",\"response\":{\"id\":\"resp_1\",\"object\":\"response\",\"status\":\"completed\",\"model\":%q,\"output\":[],\"usage\":{\"input_tokens\":1,\"output_tokens\":1,\"total_tokens\":2}}}\n\n", model)
		case strings.HasSuffix(path, ":streamGenerateContent"):
			w.Header().Set("Content-Type", "text/event-stream")
			_, _ = io.WriteString(w, `data: {"candidates":[{"content":{"role":"model","parts":[{"text":"ok"}]},"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":1,"candidatesTokenCount":1,"totalTokenCount":2}}`+"\n\n")
		case strings.HasSuffix(path, ":countTokens"):
			w.Header().Set("Content-Type", "application/json")
			_, _ = io.WriteString(w, `{"totalTokens":1}`)
		case strings.HasSuffix(path, ":embedContent"):
			w.Header().Set("Content-Type", "application/json")
			_, _ = io.WriteString(w, `{"embedding":{"values":[0.1,0.2]}}`)
		default:
			okAnswer(w, path, model, stream)
		}
	}))
	t.Cleanup(upstream.Close)

	if format == "" {
		format = "openai"
	}
	off := false
	cfg := config.DefaultConfig()
	cfg.Providers[orgPolicyProvider] = config.ProviderConfig{BaseURL: upstream.URL, APIKey: "fixture-operator", APIFormat: format,
		Models: []string{"operator-only-model"}, AutoDiscover: &off, Local: &off}
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{Name: "policy", Key: orgPolicyKey, Owner: "fixture", KeyType: "byok", Metadata: map[string]string{"org_id": orgPolicyOrg}}}
	if err := cfg.Validate(); err != nil {
		t.Fatalf("no gateway can load this config: %v", err)
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("registry: %v", err)
	}
	t.Cleanup(func() { registry.Close() })
	routing := &tenant.RoutingConfig{}
	own := &tenant.ProviderConfig{Enabled: true, APIKey: "fixture-own", APIFormat: format, Models: []string{orgPolicyModel}}
	if setUp != nil {
		setUp(routing, own)
	}
	orgs := tenant.NewStore()
	orgs.Set(orgPolicyOrg, &tenant.OrgConfig{
		Routing:   routing,
		Providers: map[string]*tenant.ProviderConfig{orgPolicyProvider: own},
		MCP:       &tenant.MCPOrgConfig{Search: &tenant.MCPSearchConfig{Enabled: true, Model: orgPolicyModel, CallsPerMinute: 60}},
	})
	keys := auth.NewKeyStore(cfg.Auth)
	srv := New(cfg, "", registry, pipeline.NewEngine(authplugin.New(keys, true)), keys, nil, nil, nil, testModelDBPtr(), orgs, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)
	return srv, calls
}

func (e orgPolicyEndpoint) call(srv *Server) *httptest.ResponseRecorder {
	path, body, contentType := e.path, e.body, "application/json"
	if path == "" {
		path = strings.TrimPrefix(e.route, "POST ")
	}
	if e.form {
		body, contentType = dispatchAudioForm()
		body = strings.Replace(body, "gpt-4o", orgPolicyModel, 1)
	}
	r := httptest.NewRequest(http.MethodPost, path, strings.NewReader(body))
	r.Header.Set("Authorization", "Bearer "+orgPolicyKey)
	r.Header.Set("Content-Type", contentType)
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, r)
	return w
}

// expectRefusal checks the 403 of rule in the endpoint's own error format.
func (e orgPolicyEndpoint) expectRefusal(t *testing.T, w *httptest.ResponseRecorder, rule orgPolicyRule) {
	t.Helper()
	var got struct {
		Error struct {
			Code     any               `json:"code"`
			Type     string            `json:"type"`
			Status   string            `json:"status"`
			Message  string            `json:"message"`
			Metadata map[string]string `json:"metadata"`
			Details  []struct {
				Reason   string            `json:"reason"`
				Metadata map[string]string `json:"metadata"`
			} `json:"details"`
		} `json:"error"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &got); err != nil {
		t.Fatalf("status %d, body is not a JSON error: %s", w.Code, w.Body)
	}
	ok := w.Code == http.StatusForbidden && strings.Contains(got.Error.Message, rule.message)
	switch e.errors {
	case "google":
		ok = ok && got.Error.Status == "PERMISSION_DENIED" && len(got.Error.Details) == 1 &&
			got.Error.Details[0].Reason == codeModelNotPermitted && got.Error.Details[0].Metadata["reason"] == rule.reason
	case "anthropic":
		ok = ok && got.Error.Type == "permission_error"
	default:
		ok = ok && got.Error.Code == codeModelNotPermitted && got.Error.Metadata["reason"] == rule.reason
	}
	if !ok {
		t.Errorf("status %d, body %s; want a 403 %s with reason %s", w.Code, w.Body, codeModelNotPermitted, rule.reason)
	}
}

func (e orgPolicyEndpoint) expectServed(t *testing.T, w *httptest.ResponseRecorder, calls int32) {
	t.Helper()
	status, want := http.StatusOK, int32(1)
	if e.unserved != 0 {
		status, want = e.unserved, 0
	}
	if w.Code != status || calls != want {
		t.Errorf("status %d after %d provider calls, want %d after %d: %s", w.Code, calls, status, want, w.Body)
	}
}

// The organization's provider lock and data policy hold on every endpoint
// that calls a provider: a provider they refuse is never called, and the
// caller gets chat's refusal. A provider the same rule allows serves the call.
func TestOrgRulesHoldOnEveryEndpoint(t *testing.T) {
	for _, e := range orgPolicyEndpoints() {
		t.Run(e.name, func(t *testing.T) {
			t.Run("no_rule", func(t *testing.T) {
				srv, calls := orgPolicyGateway(t, e.format, nil)
				w := e.call(srv)
				e.expectServed(t, w, calls.Load())
			})
			for _, rule := range orgPolicyRules() {
				t.Run(rule.name+"/refused", func(t *testing.T) {
					srv, calls := orgPolicyGateway(t, e.format, rule.refuse)
					w := e.call(srv)
					if n := calls.Load(); n != 0 {
						t.Errorf("the refused provider got %d calls", n)
					}
					e.expectRefusal(t, w, rule)
				})
				t.Run(rule.name+"/allowed", func(t *testing.T) {
					srv, calls := orgPolicyGateway(t, e.format, rule.allow)
					w := e.call(srv)
					e.expectServed(t, w, calls.Load())
				})
			}
		})
	}
}

// MCP tool search embeds its query through the embeddings endpoint, so the
// org's rules hold there too: a refused provider gets no call.
func TestOrgRulesHoldOnToolSearchEmbeddings(t *testing.T) {
	for _, rule := range orgPolicyRules() {
		for _, refused := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/refused=%t", rule.name, refused), func(t *testing.T) {
				setUp := rule.allow
				if refused {
					setUp = rule.refuse
				}
				srv, calls := orgPolicyGateway(t, "", setUp)
				key := srv.keyStore.Lookup(orgPolicyKey)
				parent := httptest.NewRequest(http.MethodPost, "/mcp", nil)
				parent.Header.Set("Authorization", "Bearer "+orgPolicyKey)
				route := &mcpSearchEmbeddingRoute{handlers: srv.handlers, admit: func(context.Context, string, int) bool { return true }}
				_, _, err := route.embed(context.Background(), mcp.Principal{Kind: mcp.PrincipalKey, OrgID: orgPolicyOrg, KeyID: key.ID}, parent,
					&models.EmbeddingRequest{Model: orgPolicyModel, Input: json.RawMessage(`"hello"`)})
				if refused && (err == nil || calls.Load() != 0) {
					t.Errorf("error %v after %d provider calls, want a refusal before any call", err, calls.Load())
				}
				if !refused && (err != nil || calls.Load() != 1) {
					t.Errorf("error %v after %d provider calls, want an answer from one call", err, calls.Load())
				}
			})
		}
	}
}

//go:embed testdata/org-policy-route-inventory.txt
var orgPolicyRouteInventory string

// Every route a caller can execute is classed by how the org's rules hold on
// it, and every "checked" route has a case in orgPolicyEndpoints. A new route
// fails here until it is classed, and a new provider endpoint until its case
// passes TestOrgRulesHoldOnEveryEndpoint. The admin, public and discovery
// routes of cap-route-inventory.txt carry no model call of a caller.
func TestEveryProviderRouteIsHeldToTheOrgRules(t *testing.T) {
	const notCovered = "not-covered-yet:"
	classes := map[string]string{}
	for _, line := range strings.Split(orgPolicyRouteInventory, "\n") {
		if line == "" || strings.HasPrefix(line, "#") {
			continue
		}
		class, route, _ := strings.Cut(line, " ")
		if classes[route] != "" {
			t.Fatalf("duplicate inventory row: %s", route)
		}
		switch ticket, gap := strings.CutPrefix(class, notCovered); {
		case gap && !strings.HasPrefix(ticket, "TH-"):
			t.Errorf("%s is not covered yet and names no ticket", route)
		case !gap && class != "checked" && class != "inherits" && class != "internal-keys" && class != "no-model-call":
			t.Fatalf("unknown class %s", class)
		}
		classes[route] = class
	}
	cases := map[string]bool{}
	for _, e := range orgPolicyEndpoints() {
		cases[e.route] = true
		if classes[e.route] != "checked" {
			t.Errorf("%s has a case but is classed %q", e.route, classes[e.route])
		}
	}
	for route, class := range classes {
		if class == "checked" && !cases[route] {
			t.Errorf("checked route without a case: %s", route)
		}
	}
	callerless := capRouteClasses(t)
	for _, rt := range capInventoryServer(t).router.Routes() {
		route := rt.Method + " " + rt.Pattern
		switch callerless[route] {
		case "admin", "public", "discovery":
			continue
		}
		if classes[route] == "" {
			t.Errorf("unclassified route: %s", route)
		}
		classes[route] = "seen"
	}
	for route, class := range classes {
		if class != "seen" {
			t.Errorf("stale route classification: %s", route)
		}
	}
}
