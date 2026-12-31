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

	"github.com/gorilla/websocket"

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
	// orgPolicyOtherProviderKey is a key of the org that may use no provider
	// the org has.
	orgPolicyOtherProviderKey = "fixture-policy-other-provider-key"
	// orgPolicyApplicationKey is a key the org created for its application.
	orgPolicyApplicationKey = "fixture-policy-application-key"
)

// onAllEndpoints is routing.provider_rules_all_endpoints of an org whose
// provider rules hold on every call that reaches a provider.
var onAllEndpoints = true

// orgPolicyKeys are platform keys of the org, so each of them may bring a
// provider key in the header, and one key of its application.
func orgPolicyKeys() []config.AuthKeyConfig {
	org := map[string]string{"org_id": orgPolicyOrg, "auth_platform_byok": "true"}
	return []config.AuthKeyConfig{
		{Name: "policy", Key: orgPolicyKey, Owner: "fixture", KeyType: "byok", Metadata: org},
		{Name: "other-provider", Key: orgPolicyOtherProviderKey, Owner: "fixture", KeyType: "byok", Providers: []string{"another"}, Metadata: org},
		{Name: "application", Key: orgPolicyApplicationKey, Owner: "fixture", KeyType: "byok", Metadata: map[string]string{"org_id": orgPolicyOrg}},
	}
}

// orgPolicyRule is one organization rule. refuse sets up the org so that the
// rule refuses its provider, allow so that the same rule lets it serve.
type orgPolicyRule struct {
	name, reason, message string
	refuse, allow         func(*tenant.RoutingConfig, *tenant.ProviderConfig)
}

func orgPolicyRules() []orgPolicyRule { return orgPolicyRulesFor(orgPolicyProvider) }

// orgPolicyRulesFor is orgPolicyRules for an org whose provider is providerID.
// Each rule holds on every endpoint.
func orgPolicyRulesFor(providerID string) []orgPolicyRule {
	type (
		routing  = tenant.RoutingConfig
		provider = tenant.ProviderConfig
	)
	lock := func(allowed, denied []string) func(*routing, *provider) {
		return func(r *routing, _ *provider) {
			r.ProviderLock = &tenant.ProviderLockConfig{Enabled: true, AllowedProviders: allowed, DenyProviders: denied}
			r.ProviderRulesAllEndpoints = &onAllEndpoints
		}
	}
	data := func(policy tenant.DataPolicyConfig, attested bool) func(*routing, *provider) {
		return func(r *routing, p *provider) {
			r.DataPolicy, r.ProviderRulesAllEndpoints = &policy, &onAllEndpoints
			p.ZDRAttested, p.DataRegion = attested, "us"
		}
	}
	return []orgPolicyRule{
		{"deny_providers", eligibility.CodeOrgProviderDenied, "your organization's provider lock does not allow provider " + providerID,
			lock(nil, []string{providerID}), lock(nil, []string{"other"})},
		{"allowed_providers", eligibility.CodeOrgProviderDenied, "your organization's provider lock does not allow provider " + providerID,
			lock([]string{"other"}, nil), lock([]string{providerID}, nil)},
		{"zdr", eligibility.CodeDataPolicyZDR, "provider " + providerID + " is not attested ZDR",
			data(tenant.DataPolicyConfig{ZDR: true}, false), data(tenant.DataPolicyConfig{ZDR: true}, true)},
		{"data_collection", eligibility.CodeDataPolicyCollection, "provider " + providerID + " is not attested",
			data(tenant.DataPolicyConfig{DataCollection: "deny"}, false), data(tenant.DataPolicyConfig{DataCollection: "deny"}, true)},
		{"allowed_regions", eligibility.CodeRegionNotAllowed, "provider " + providerID + "'s data region is not in an allowed region",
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
	// provider is the one provider the endpoint can call, for an endpoint
	// that names it itself; "" is orgPolicyProvider.
	provider string
	// removes is a call that only removes an object or stops a run, which the
	// org's rules let pass.
	removes bool
	// headerKey sends the call with a provider key in the header.
	headerKey bool
	// metadata is the caller's x-agentcc-metadata header.
	metadata string
	// unserved is the status of an allowed call that calls no provider before
	// it is answered.
	unserved int
}

func (e orgPolicyEndpoint) providerID() string {
	if e.provider == "" {
		return orgPolicyProvider
	}
	return e.provider
}

// webSocket reports whether the endpoint is a speech vendor's own streaming API.
func (e orgPolicyEndpoint) webSocket() bool {
	return strings.HasPrefix(e.route, "GET /deepgram/") || strings.HasPrefix(e.route, "GET /cartesia/")
}

func orgPolicyEndpoints() []orgPolicyEndpoint {
	const (
		m         = `{"model":"` + orgPolicyModel + `",`
		gemini    = `{"contents":[{"role":"user","parts":[{"text":"hello"}]}]}`
		v1beta    = "POST /v1beta/models/{model_action}"
		qualified = "POST /v1beta/models/{provider}/{model_action...}"
	)
	endpoints := []orgPolicyEndpoint{
		{name: "chat", route: "POST /v1/chat/completions", body: m + `"messages":[{"role":"user","content":"hello"}]}`},
		{name: "chat_header_key", route: "POST /v1/chat/completions", body: m + `"messages":[{"role":"user","content":"hello"}]}`, headerKey: true},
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
		{name: "systemone", route: "POST /v1/systemone", body: m + `"state":{"ticket":"hello"},"questions":{"resolved":{"type":"noul","instructions":"hello"}}}`, format: "systemone"},
		{name: "decisions", route: "POST /v1/decisions", body: m + `"input":"hello","questions":[{"type":"predicate","name":"resolved","instructions":"hello"}]}`},
		{name: "deepgram_listen", route: "GET /deepgram/v1/listen", path: "/deepgram/v1/listen?model=nova-3&encoding=linear16&sample_rate=16000", format: "deepgram"},
		{name: "deepgram_speak", route: "GET /deepgram/v1/speak", path: "/deepgram/v1/speak?model=aura-2-thalia-en", format: "deepgram"},
		// Cartesia synthesis names its model after the connection is up.
		{name: "cartesia_tts", route: "GET /cartesia/tts/websocket", format: "cartesia"},
		{name: "cartesia_stt", route: "GET /cartesia/stt/websocket", path: "/cartesia/stt/websocket?model=ink-whisper&encoding=pcm_s16le&sample_rate=16000", format: "cartesia"},
		{name: "cartesia_stt_turns", route: "GET /cartesia/stt/turns/websocket", path: "/cartesia/stt/turns/websocket?model=ink-2&encoding=pcm_s16le&sample_rate=16000", format: "cartesia"},
		// A video job is accepted here and sent to its provider by the worker.
		{name: "videos", route: "POST /v1/videos", body: videoTestBody, provider: "byteplus", unserved: http.StatusAccepted},
	}
	return append(endpoints, orgPolicyStoredObjectEndpoints()...)
}

// orgPolicyStoredObjectEndpoints are the calls on objects that OpenAI keeps.
// Most of them name no model, and the rules hold on them the same.
func orgPolicyStoredObjectEndpoints() []orgPolicyEndpoint {
	const (
		message = `{"role":"user","content":"hello"}`
		run     = `{"assistant_id":"asst_1"}`
	)
	var endpoints []orgPolicyEndpoint
	for _, o := range []struct{ route, body string }{
		{"GET /v1/assistants", ""},
		{"POST /v1/assistants", `{"model":"gpt-4o"}`},
		{"GET /v1/assistants/{assistant_id}", ""},
		{"POST /v1/assistants/{assistant_id}", `{"name":"hello"}`},
		{"DELETE /v1/assistants/{assistant_id}", ""},
		{"POST /v1/threads", `{}`},
		{"POST /v1/threads/runs", run},
		{"GET /v1/threads/{thread_id}", ""},
		{"POST /v1/threads/{thread_id}", `{}`},
		{"DELETE /v1/threads/{thread_id}", ""},
		{"GET /v1/threads/{thread_id}/messages", ""},
		{"POST /v1/threads/{thread_id}/messages", message},
		{"GET /v1/threads/{thread_id}/messages/{message_id}", ""},
		{"POST /v1/threads/{thread_id}/messages/{message_id}", `{}`},
		{"DELETE /v1/threads/{thread_id}/messages/{message_id}", ""},
		{"GET /v1/threads/{thread_id}/runs", ""},
		{"POST /v1/threads/{thread_id}/runs", run},
		{"GET /v1/threads/{thread_id}/runs/{run_id}", ""},
		{"POST /v1/threads/{thread_id}/runs/{run_id}", `{}`},
		{"POST /v1/threads/{thread_id}/runs/{run_id}/cancel", ""},
		{"POST /v1/threads/{thread_id}/runs/{run_id}/submit_tool_outputs", `{"tool_outputs":[{"tool_call_id":"call_1","output":"hello"}]}`},
		{"GET /v1/threads/{thread_id}/runs/{run_id}/steps", ""},
		{"GET /v1/threads/{thread_id}/runs/{run_id}/steps/{step_id}", ""},
		{"GET /v1/vector_stores", ""},
		{"POST /v1/vector_stores", `{"name":"hello"}`},
		{"GET /v1/vector_stores/{vector_store_id}", ""},
		{"POST /v1/vector_stores/{vector_store_id}", `{"name":"hello"}`},
		{"DELETE /v1/vector_stores/{vector_store_id}", ""},
		{"POST /v1/vector_stores/{vector_store_id}/search", `{"query":"hello"}`},
		{"GET /v1/vector_stores/{vector_store_id}/files", ""},
		{"POST /v1/vector_stores/{vector_store_id}/files", `{"file_id":"file_1"}`},
		{"DELETE /v1/vector_stores/{vector_store_id}/files/{file_id}", ""},
		{"POST /v1/vector_stores/{vector_store_id}/file_batches", `{"file_ids":["file_1"]}`},
	} {
		_, pattern, _ := strings.Cut(o.route, " ")
		path := pattern
		for _, segment := range strings.Split(pattern, "/") {
			if strings.HasPrefix(segment, "{") {
				path = strings.Replace(path, segment, strings.Trim(segment, "{}")+"_1", 1)
			}
		}
		endpoints = append(endpoints, orgPolicyEndpoint{
			name: strings.NewReplacer(" /v1/", "_", "/", "_", "{", "", "}", "").Replace(o.route), route: o.route,
			path: path, body: o.body, provider: openAIProviderID,
			removes: strings.Contains(orgPolicyRouteInventory, "\nonly-removes "+o.route+"\n"),
		})
	}
	return endpoints
}

func orgPolicyStoredObject(path string) bool {
	return strings.HasPrefix(path, "/v1/assistants") || strings.HasPrefix(path, "/v1/threads") || strings.HasPrefix(path, "/v1/vector_stores")
}

// orgPolicyGateway is a gateway whose one org serves orgPolicyModel on its own
// key from its provider orgPolicyProvider. calls counts the model calls.
func orgPolicyGateway(t *testing.T, format string, setUp func(*tenant.RoutingConfig, *tenant.ProviderConfig)) (*Server, *atomic.Int32) {
	t.Helper()
	return orgPolicyGatewayOn(t, orgPolicyProvider, format, setUp)
}

// gateway is orgPolicyGateway with the provider that e calls.
func (e orgPolicyEndpoint) gateway(t *testing.T, setUp func(*tenant.RoutingConfig, *tenant.ProviderConfig)) (*Server, *atomic.Int32) {
	t.Helper()
	if e.route != "POST /v1/videos" {
		return orgPolicyGatewayOn(t, e.providerID(), e.format, setUp)
	}
	f := newVideoHTTP(t)
	routing, own := &tenant.RoutingConfig{}, &tenant.ProviderConfig{Enabled: true, APIKey: "fixture-own"}
	if setUp != nil {
		setUp(routing, own)
	}
	f.s.handlers.tenantStore.Set(orgPolicyOrg, &tenant.OrgConfig{Routing: routing, Providers: map[string]*tenant.ProviderConfig{e.provider: own}})
	var keys []auth.SyncedKey
	for _, key := range orgPolicyKeys() {
		keys = append(keys, auth.SyncedKey{ID: key.Name, Name: key.Name, KeyHash: auth.HashKey(key.Key), Providers: key.Providers, Metadata: key.Metadata})
	}
	f.s.keyStore.LoadFromHashes(keys)
	return f.s, new(atomic.Int32)
}

func orgPolicyGatewayOn(t *testing.T, providerID, format string, setUp func(*tenant.RoutingConfig, *tenant.ProviderConfig)) (*Server, *atomic.Int32) {
	t.Helper()
	upstream, calls := startOrgPolicyUpstream(t)
	if format == "" {
		format = "openai"
	}
	off := false
	cfg := config.DefaultConfig()
	cfg.Providers[providerID] = config.ProviderConfig{BaseURL: upstream.URL, APIKey: "fixture-operator", APIFormat: format,
		Models: []string{"operator-only-model"}, AutoDiscover: &off, Local: &off}
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = orgPolicyKeys()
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
		Providers: map[string]*tenant.ProviderConfig{providerID: own},
		MCP:       &tenant.MCPOrgConfig{Search: &tenant.MCPSearchConfig{Enabled: true, Model: orgPolicyModel, CallsPerMinute: 60}},
	})
	keys := auth.NewKeyStore(cfg.Auth)
	srv := New(cfg, "", registry, pipeline.NewEngine(authplugin.New(keys, true)), keys, nil, nil, nil, testModelDBPtr(), orgs, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)
	return srv, calls
}

// startOrgPolicyUpstream is a provider that answers every endpoint. The count
// is of its model calls.
func startOrgPolicyUpstream(t *testing.T) (*httptest.Server, *atomic.Int32) {
	t.Helper()
	calls := new(atomic.Int32)
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if websocket.IsWebSocketUpgrade(r) {
			calls.Add(1)
			upgrader := websocket.Upgrader{}
			if conn, err := upgrader.Upgrade(w, r, nil); err == nil {
				conn.Close()
			}
			return
		}
		if orgPolicyStoredObject(r.URL.Path) {
			calls.Add(1)
			w.Header().Set("Content-Type", "application/json")
			_, _ = io.WriteString(w, `{"id":"ok_1","object":"thing","status":"completed","data":[]}`)
			return
		}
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
		case strings.HasSuffix(path, "/decisions"), strings.HasSuffix(path, "/systemone"):
			w.Header().Set("Content-Type", "application/json")
			_, _ = io.WriteString(w, decisionAnswer)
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
	return upstream, calls
}

func (e orgPolicyEndpoint) call(srv *Server) *httptest.ResponseRecorder {
	return e.callWith(srv, orgPolicyKey)
}

func (e orgPolicyEndpoint) callWith(srv *Server, key string) *httptest.ResponseRecorder {
	method, pattern, _ := strings.Cut(e.route, " ")
	path, body, contentType := e.path, e.body, "application/json"
	if path == "" {
		path = pattern
	}
	if e.webSocket() {
		return dialOrgPolicyWebSocket(srv, path, key)
	}
	if e.form {
		body, contentType = dispatchAudioForm()
		body = strings.Replace(body, "gpt-4o", orgPolicyModel, 1)
	}
	r := httptest.NewRequest(method, path, strings.NewReader(body))
	r.Header.Set("Authorization", "Bearer "+key)
	r.Header.Set("Content-Type", contentType)
	r.Header.Set("Idempotency-Key", "fixture-idempotency-key") // a video job needs one
	if e.headerKey {
		r.Header.Set(models.ProviderKeyHeader, "fixture-header-key")
		r.Header.Set(platformProviderHintHeader, e.providerID())
	}
	if e.metadata != "" {
		r.Header.Set("x-agentcc-metadata", e.metadata)
	}
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, r)
	return w
}

// dialOrgPolicyWebSocket opens path and returns the gateway's answer to the
// handshake: 101, or its refusal as plain HTTP.
func dialOrgPolicyWebSocket(srv *Server, path, key string) *httptest.ResponseRecorder {
	gateway := httptest.NewServer(srv.httpServer.Handler)
	defer gateway.Close()
	w := httptest.NewRecorder()
	conn, resp, err := websocket.DefaultDialer.Dial("ws"+strings.TrimPrefix(gateway.URL, "http")+path, http.Header{"Authorization": {"Bearer " + key}})
	if conn != nil {
		conn.Close()
	}
	if resp == nil {
		w.Code = 0
		fmt.Fprint(w.Body, err)
		return w
	}
	w.Code = resp.StatusCode
	if err != nil {
		_, _ = io.Copy(w.Body, resp.Body)
	}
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
	switch {
	case e.unserved != 0:
		status, want = e.unserved, 0
	case e.webSocket():
		status = http.StatusSwitchingProtocols
	}
	if w.Code != status || calls != want {
		t.Errorf("status %d after %d provider calls, want %d after %d: %s", w.Code, calls, status, want, w.Body)
	}
}

// The provider lock and data policy of an organization that extends them hold
// on every endpoint that calls a provider: a provider they refuse is never
// called, and the caller gets chat's refusal. A provider the same rule allows serves the call.
// A call that only removes an object or stops a run is served in both cases.
func TestOrgRulesHoldOnEveryEndpoint(t *testing.T) {
	for _, e := range orgPolicyEndpoints() {
		t.Run(e.name, func(t *testing.T) {
			t.Run("no_rule", func(t *testing.T) {
				srv, calls := e.gateway(t, nil)
				w := e.call(srv)
				e.expectServed(t, w, calls.Load())
			})
			for _, rule := range orgPolicyRulesFor(e.providerID()) {
				t.Run(rule.name+"/refused", func(t *testing.T) {
					srv, calls := e.gateway(t, rule.refuse)
					w := e.call(srv)
					if e.removes {
						e.expectServed(t, w, calls.Load())
						return
					}
					if n := calls.Load(); n != 0 {
						t.Errorf("the refused provider got %d calls", n)
					}
					e.expectRefusal(t, w, rule)
				})
				t.Run(rule.name+"/allowed", func(t *testing.T) {
					srv, calls := e.gateway(t, rule.allow)
					w := e.call(srv)
					e.expectServed(t, w, calls.Load())
				})
			}
		})
	}
}

// onChatOnly sets up an org as setUp does, with rules that the org has not
// extended to every endpoint.
func onChatOnly(setUp func(*tenant.RoutingConfig, *tenant.ProviderConfig)) func(*tenant.RoutingConfig, *tenant.ProviderConfig) {
	return func(r *tenant.RoutingConfig, p *tenant.ProviderConfig) {
		setUp(r, p)
		r.ProviderRulesAllEndpoints = nil
	}
}

// Rules that an organization has not extended to every endpoint hold on chat
// completions and Messages. Every other call is served by the provider they
// refuse, and so is a run of the platform for the organization, which is a chat
// call with the platform's key, with a provider key in the header or without.
func TestOrgRulesHoldOnChatAndMessagesUnlessExtended(t *testing.T) {
	for _, e := range orgPolicyEndpoints() {
		for _, rule := range orgPolicyRulesFor(e.providerID()) {
			t.Run(e.name+"/"+rule.name, func(t *testing.T) {
				srv, calls := e.gateway(t, onChatOnly(rule.refuse))
				key := orgPolicyApplicationKey
				if e.headerKey {
					key = orgPolicyKey
				}
				w := e.callWith(srv, key)
				switch e.name {
				case "chat", "messages", "messages_count_tokens":
					if n := calls.Load(); n != 0 {
						t.Errorf("the refused provider got %d calls", n)
					}
					e.expectRefusal(t, w, rule)
				default:
					e.expectServed(t, w, calls.Load())
				}
				if e.name == "chat" {
					e.expectServed(t, e.callWith(srv, orgPolicyKey), calls.Load())
				}
			})
		}
	}
}

// A model that no provider serves falls back only to a provider that the
// organization's rules allow. A run of the platform whose fallback they refuse
// is told that its model is not served, and the platform then sends the run to
// its own provider; an organization that extends the rules gets their refusal.
func TestAPlatformRunFallsBackToAProviderTheOrgRulesAllow(t *testing.T) {
	const body = `{"model":"unlisted-model","models":["` + orgPolicyModel + `"],"messages":[{"role":"user","content":"hi"}]}`
	rule := orgPolicyRules()[0]
	for _, tc := range []struct {
		name, key string
		setUp     func(*tenant.RoutingConfig, *tenant.ProviderConfig)
		status    int
	}{
		{"run_allowed", orgPolicyKey, onChatOnly(rule.allow), http.StatusOK},
		{"run_refused", orgPolicyKey, onChatOnly(rule.refuse), http.StatusNotFound},
		{"run_refused_extended", orgPolicyKey, rule.refuse, http.StatusForbidden},
		{"application_refused", orgPolicyApplicationKey, onChatOnly(rule.refuse), http.StatusForbidden},
	} {
		t.Run(tc.name, func(t *testing.T) {
			srv, calls := orgPolicyGateway(t, "", tc.setUp)
			w := orgPolicyPost(srv, tc.key, "/v1/chat/completions", body)
			if served := calls.Load() == 1; w.Code != tc.status || served != (tc.status == http.StatusOK) {
				t.Errorf("status %d after %d calls, want %d: %s", w.Code, calls.Load(), tc.status, w.Body)
			}
		})
	}
}

// The gateway alone says which calls only remove an object: a caller who names
// such an operation in the request's metadata is still held to the rules.
func TestCallerCannotNameARemovingOperation(t *testing.T) {
	named := map[string]string{"_operation": "assistants.delete", "operation": "assistants.delete"}
	for _, endpoint := range []string{
		"chat", "anthropic_messages", "anthropic_count_tokens", "completion", "responses", "embedding",
		"image", "speech", "speech_stream", "transcription", "translation", "rerank", "ocr", "search",
		"decision", "genai_generate", "genai_stream", "genai_count_tokens", "genai_embed", "video",
		"assistants", "vector_stores", "files",
	} {
		named[endpoint+"_operation"] = "assistants.delete"
	}
	metadata, err := json.Marshal(named)
	if err != nil {
		t.Fatal(err)
	}
	for _, e := range orgPolicyEndpoints() {
		if e.removes || e.webSocket() {
			continue // a WebSocket route reads no metadata of the caller
		}
		t.Run(e.name, func(t *testing.T) {
			rule := orgPolicyRulesFor(e.providerID())[0]
			srv, calls := e.gateway(t, rule.refuse)
			e.metadata = string(metadata)
			w := e.call(srv)
			if n := calls.Load(); n != 0 {
				t.Errorf("the refused provider got %d calls", n)
			}
			e.expectRefusal(t, w, rule)
		})
	}
}

// A provider the key itself may not use gets the key's refusal, the same with
// the org's rules as without them.
func TestKeyRefusalComesBeforeTheOrgRules(t *testing.T) {
	for _, e := range orgPolicyEndpoints() {
		t.Run(e.name, func(t *testing.T) {
			answer := func(setUp func(*tenant.RoutingConfig, *tenant.ProviderConfig)) string {
				srv, calls := e.gateway(t, setUp)
				w := e.callWith(srv, orgPolicyOtherProviderKey)
				if w.Code < 400 || calls.Load() != 0 {
					t.Errorf("status %d after %d provider calls, want the key's refusal: %s", w.Code, calls.Load(), w.Body)
				}
				return fmt.Sprint(w.Code, w.Body)
			}
			without, with := answer(nil), answer(orgPolicyRulesFor(e.providerID())[0].refuse)
			if with != without {
				t.Errorf("with the org's rule: %s\nwithout it: %s", with, without)
			}
		})
	}
}

// MCP tool search embeds its query through the embeddings endpoint, so rules
// that the org extends hold there too: a refused provider gets no call.
func TestOrgRulesHoldOnToolSearchEmbeddings(t *testing.T) {
	for _, rule := range orgPolicyRules() {
		for _, tc := range []struct {
			name    string
			setUp   func(*tenant.RoutingConfig, *tenant.ProviderConfig)
			refused bool
		}{
			{"allowed", rule.allow, false},
			{"refused", rule.refuse, true},
			{"rule_on_chat", onChatOnly(rule.refuse), false},
		} {
			t.Run(rule.name+"/"+tc.name, func(t *testing.T) {
				refused := tc.refused
				srv, calls := orgPolicyGateway(t, "", tc.setUp)
				key := srv.keyStore.Lookup(orgPolicyApplicationKey)
				parent := httptest.NewRequest(http.MethodPost, "/mcp", nil)
				parent.Header.Set("Authorization", "Bearer "+orgPolicyApplicationKey)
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
// it, and every "checked" or "only-removes" route has a case in orgPolicyEndpoints. A new route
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
		case !gap && class != "checked" && class != "only-removes" && class != "inherits" && class != "internal-keys" && class != "no-model-call":
			t.Fatalf("unknown class %s", class)
		}
		classes[route] = class
	}
	cases := map[string]bool{}
	for _, e := range orgPolicyEndpoints() {
		cases[e.route] = true
		want := "checked"
		if e.removes {
			want = "only-removes"
		}
		if classes[e.route] != want {
			t.Errorf("%s has a case but is classed %q", e.route, classes[e.route])
		}
	}
	for route, class := range classes {
		if (class == "checked" || class == "only-removes") && !cases[route] {
			t.Errorf("%s route without a case: %s", class, route)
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
