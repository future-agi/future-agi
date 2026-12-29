package server

// A request the gateway refuses while choosing its provider (a provider
// lock, an unknown model, a model outside the key's access groups, the key's
// provider list, the cost-cap qualification) is refused before the pipeline,
// whose plugins authenticate the key and write the request log, has run.
// The rule: such a request whose key authenticates gets one request-log row,
// with the answer's status and error code, error_source "gateway" and no
// request or response body. A request whose key does not authenticate is
// answered as the pipeline answers it (401) and gets no row.

import (
	"bytes"
	"context"
	"encoding/json"
	"mime/multipart"
	"net/http"
	"net/http/httptest"
	"regexp"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/metrics"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	loggingplugin "github.com/futureagi/agentcc-gateway/internal/plugins/logging"
	prometheusplugin "github.com/futureagi/agentcc-gateway/internal/plugins/prometheus"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const (
	rrlOrg      = "org-route-refusal-log"
	rrlKey      = "sk-agentcc-rrl-org-key-0123456789abcdef"
	rrlGroupKey = "sk-agentcc-rrl-group-key-0123456789abcd"
	rrlBadKey   = "sk-agentcc-rrl-not-a-key-0123456789abcd"
	rrlModelKey = "sk-agentcc-rrl-model-key-0123456789abcd"
	rrlExpKey   = "sk-agentcc-rrl-expired-key-0123456789ab"
)

// rrlGateway is a gateway with the auth and logging plugins, its request log
// sent to a recording webhook with bodies kept (content mode full, the
// default). The org holds its own "openai" (m-chat), a disabled org-only
// "acme-off" and an org-only Anthropic-format "acme-claude"; the org
// providers point at the test upstream's private address. rrlGroupKey has
// the access group "small", which holds only other-model. entries flushes the
// log and returns every entry the webhook received.
func rrlGateway(t *testing.T) (srv *Server, up *plUpstream, entries func() []map[string]any) {
	t.Helper()
	srv, up, entries, _ = rrlGatewayWithMetrics(t)
	return srv, up, entries
}

// rrlGatewayWithMetrics is rrlGateway with the prometheus plugin too,
// counting into the registry it returns.
func rrlGatewayWithMetrics(t *testing.T) (srv *Server, up *plUpstream, entries func() []map[string]any, reg *metrics.Registry) {
	t.Helper()
	up = newPLUpstream(t)
	sink := startR7LogSink(t)
	cfg := config.DefaultConfig()
	cfg.Routing.ProviderLock = config.ProviderLockConfig{Enabled: true}
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{Name: "rrl", Key: rrlKey, Owner: "t", KeyType: "byok", Metadata: map[string]string{"org_id": rrlOrg}},
		{Name: "rrl-groups", Key: rrlGroupKey, Owner: "t", KeyType: "byok", Metadata: map[string]string{"org_id": rrlOrg, "access_groups": "small"}},
		{Name: "rrl-models", Key: rrlModelKey, Owner: "t", KeyType: "byok", Models: []string{"other-model"}, Metadata: map[string]string{"org_id": rrlOrg}},
		{Name: "rrl-expired", Key: rrlExpKey, Owner: "t", KeyType: "byok", ExpiresAt: "2020-01-01T00:00:00Z", Models: []string{"other-model"}, Metadata: map[string]string{"org_id": rrlOrg}},
	}
	cfg.Routing.AccessGroups = config.AccessGroupsConfig{"small": {Models: []string{"other-model"}}}
	off := false
	cfg.Providers["openai"] = config.ProviderConfig{BaseURL: up.URL, APIKey: "operator-openai-key", APIFormat: "openai", Models: []string{"m-chat"}, AutoDiscover: &off}
	cfg.Providers["other"] = config.ProviderConfig{BaseURL: up.URL, APIKey: "operator-other-key", APIFormat: "openai", Models: []string{"other-model"}, AutoDiscover: &off}
	cfg.OrgProviders.AllowPrivateURLs = true
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatalf("creating registry: %v", err)
	}
	t.Cleanup(func() { registry.Close() })
	tenants := tenant.NewStore()
	tenants.Set(rrlOrg, &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{
		"openai":      {Enabled: true, APIKey: "org-openai-key", Models: []string{"m-chat"}},
		"acme-off":    {Enabled: false, APIKey: "org-off-key", APIFormat: "openai", BaseURL: up.URL, Models: []string{"m-chat"}},
		"acme-claude": {Enabled: true, APIKey: "org-claude-key", APIFormat: "anthropic", BaseURL: up.URL, Models: []string{"c-msg"}},
	}})
	keyStore := auth.NewKeyStore(cfg.Auth)
	flusher := loggingplugin.NewLogFlusher(sink.URL, "", time.Hour, 100)
	logPlugin := loggingplugin.New(config.RequestLoggingConfig{Enabled: true, IncludeBodies: true}, tenants)
	logPlugin.SetFlusher(flusher)
	reg = metrics.NewRegistry()
	srv = New(cfg, "", registry, pipeline.NewEngine(authplugin.New(keyStore, true), logPlugin, prometheusplugin.New(reg, true)), keyStore, nil, nil, nil, testModelDBPtr(), tenants, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)
	entries = func() []map[string]any {
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		flusher.Close(ctx)
		sink.mu.Lock()
		defer sink.mu.Unlock()
		return append([]map[string]any(nil), sink.entries...)
	}
	return srv, up, entries, reg
}

// rrlRequest is one request to an endpoint: its path, content type and body.
type rrlRequest struct {
	name, path, contentType string
	body                    []byte
}

func rrlJSON(name, path, body string) rrlRequest {
	return rrlRequest{name: name, path: path, contentType: "application/json", body: []byte(body)}
}

// rrlMultipart is an audio upload naming model.
func rrlMultipart(t *testing.T, name, path, model string) rrlRequest {
	t.Helper()
	var buf bytes.Buffer
	mw := multipart.NewWriter(&buf)
	fw, err := mw.CreateFormFile("file", "a.wav")
	if err != nil {
		t.Fatal(err)
	}
	_, _ = fw.Write([]byte("RIFF0000WAVEfmt "))
	_ = mw.WriteField("model", model)
	_ = mw.Close()
	return rrlRequest{name: name, path: path, contentType: mw.FormDataContentType(), body: buf.Bytes()}
}

func rrlDo(srv *Server, req rrlRequest, key, lock string) *httptest.ResponseRecorder {
	r := httptest.NewRequest(http.MethodPost, req.path, bytes.NewReader(req.body))
	r.Header.Set("Content-Type", req.contentType)
	r.Header.Set("Authorization", "Bearer "+key)
	if strings.HasPrefix(req.path, "/v1/messages") {
		r.Header.Set("anthropic-version", "2023-06-01")
	}
	if lock != "" {
		r.Header.Set("x-agentcc-provider-lock", lock)
	}
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, r)
	return w
}

// rrlOneRefusalRow checks that entries hold exactly one row, for the refused
// request: its status is the answer's, its error code is set (and is the
// answer's, when wantCode is given), its error is the gateway's own, it names
// the key that authenticated, and it carries no request or response body.
func rrlOneRefusalRow(t *testing.T, w *httptest.ResponseRecorder, entries []map[string]any, wantCode string) map[string]any {
	t.Helper()
	if len(entries) != 1 {
		t.Fatalf("%d request-log rows, want 1 for the refused request (answer %d %s)", len(entries), w.Code, w.Body.String())
	}
	e := entries[0]
	if got, _ := e["status_code"].(float64); int(got) != w.Code {
		t.Errorf("row status_code = %v, want the answer's %d", e["status_code"], w.Code)
	}
	code, _ := e["error_code"].(string)
	if code == "" || (wantCode != "" && code != wantCode) {
		t.Errorf("row error_code = %q, want %q", code, wantCode)
	}
	if e["error_source"] != "gateway" {
		t.Errorf("row error_source = %v, want gateway", e["error_source"])
	}
	if e["is_error"] != true {
		t.Errorf("row is_error = %v, want true", e["is_error"])
	}
	if id, _ := e["auth_key_id"].(string); id == "" {
		t.Errorf("row has no auth_key_id; the refused request's key authenticated")
	}
	for _, field := range []string{"request_body", "response_body"} {
		if _, ok := e[field]; ok {
			t.Errorf("row carries %s; a route-stage refusal's row has no body", field)
		}
	}
	return e
}

// A served request's row does carry its body here (content mode full), so
// the no-body checks below are not vacuous.
func TestRouteRefusalLogServedRowCarriesBody(t *testing.T) {
	srv, _, entries := rrlGateway(t)
	w := rrlDo(srv, rrlJSON("chat", "/v1/chat/completions", plChatBody), rrlKey, "")
	if w.Code != http.StatusOK {
		t.Fatalf("served chat -> %d %s", w.Code, w.Body.String())
	}
	rows := entries()
	if len(rows) != 1 {
		t.Fatalf("%d rows, want 1", len(rows))
	}
	if _, ok := rows[0]["request_body"]; !ok {
		t.Fatalf("a served request's row has no request_body; the no-body checks would prove nothing (row %v)", rows[0])
	}
}

// Chat's route stage (resolveRoute and the checks after it): each refusal of
// a request whose key authenticates gets one row.
func TestRouteRefusalChatAuthenticatedGetsOneRow(t *testing.T) {
	chat := rrlJSON("chat", "/v1/chat/completions", plChatBody)
	for _, tc := range []struct {
		name, key, lock string
		req             rrlRequest
		wantStatus      int
		wantCode        string
		wantLockTarget  string
		wantModel       string
	}{
		{"lock to a missing provider", rrlKey, "nope", chat, http.StatusNotFound, "provider_not_found", "nope", "m-chat"},
		{"lock to a provider the key may not use", rrlKey, "acme-off", chat, http.StatusForbidden, "permission_denied", "acme-off", "m-chat"},
		{"unknown model", rrlKey, "", rrlJSON("chat", "/v1/chat/completions", `{"model":"no-such-model","messages":[{"role":"user","content":"hi"}]}`), 0, "", "", "no-such-model"},
		{"model outside the key's access groups", rrlGroupKey, "", chat, http.StatusForbidden, "", "", "m-chat"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			srv, up, entries := rrlGateway(t)
			w := rrlDo(srv, tc.req, tc.key, tc.lock)
			if w.Code < 400 || (tc.wantStatus != 0 && w.Code != tc.wantStatus) {
				t.Fatalf("-> %d %s, want refusal %d", w.Code, w.Body.String(), tc.wantStatus)
			}
			if tc.wantCode != "" && r7Code(w) != tc.wantCode {
				t.Fatalf("-> %d %s, want code %s", w.Code, r7Code(w), tc.wantCode)
			}
			if calls := up.snapshot(); len(calls) != 0 {
				t.Fatalf("upstream calls = %q, want none", calls)
			}
			row := rrlOneRefusalRow(t, w, entries(), r7Code(w))
			if row["model"] != tc.wantModel {
				t.Errorf("row model = %v, want %q, the model as requested", row["model"], tc.wantModel)
			}
			if tc.wantLockTarget != "" {
				meta, _ := row["metadata"].(map[string]any)
				if meta["provider_lock_target"] != tc.wantLockTarget {
					t.Errorf("row metadata provider_lock_target = %v, want %q (metadata %v)", meta["provider_lock_target"], tc.wantLockTarget, meta)
				}
			}
		})
	}
}

// A request whose key does not authenticate gets the pipeline's answer, 401,
// before any route-stage answer, and no row.
func TestRouteRefusalUnauthenticatedGets401AndNoRow(t *testing.T) {
	for _, tc := range []struct {
		name, lock string
		req        rrlRequest
	}{
		{"lock to a missing provider", "nope", rrlJSON("chat", "/v1/chat/completions", plChatBody)},
		{"lock to a provider the key may not use", "acme-off", rrlJSON("chat", "/v1/chat/completions", plChatBody)},
		{"unknown model", "", rrlJSON("chat", "/v1/chat/completions", `{"model":"no-such-model","messages":[{"role":"user","content":"hi"}]}`)},
		{"unknown model on embeddings", "", rrlJSON("embeddings", "/v1/embeddings", `{"model":"no-such-model","input":"hi"}`)},
		{"unknown model on messages", "", rrlJSON("messages", "/v1/messages", `{"model":"no-such-model","max_tokens":16,"messages":[{"role":"user","content":"hi"}]}`)},
	} {
		t.Run(tc.name, func(t *testing.T) {
			srv, up, entries := rrlGateway(t)
			w := rrlDo(srv, tc.req, rrlBadKey, tc.lock)
			if w.Code != http.StatusUnauthorized {
				t.Fatalf("-> %d %s, want 401: the key is checked before the route-stage answer", w.Code, w.Body.String())
			}
			if calls := up.snapshot(); len(calls) != 0 {
				t.Fatalf("upstream calls = %q, want none", calls)
			}
			if rows := entries(); len(rows) != 0 {
				t.Fatalf("%d request-log rows for an unauthenticated request, want none: %v", len(rows), rows)
			}
		})
	}
}

// Every other endpoint that resolves its provider before the pipeline: an
// unknown model refused for a key that authenticates gets one row; for a key
// that does not, 401 and no row. Search is the one exception for the row:
// its requests name no model and the request log keeps none of them, served
// or refused, so an unknown search provider gets the same 401 rule and no
// row either way.
func TestRouteRefusalEveryRoutedEndpoint(t *testing.T) {
	const m = "no-such-model"
	reqs := []rrlRequest{
		rrlJSON("completions", "/v1/completions", `{"model":"`+m+`","prompt":"hi"}`),
		rrlJSON("embeddings", "/v1/embeddings", `{"model":"`+m+`","input":"hi"}`),
		rrlJSON("images", "/v1/images/generations", `{"model":"`+m+`","prompt":"a cat"}`),
		rrlJSON("speech", "/v1/audio/speech", `{"model":"`+m+`","input":"hi","voice":"alloy"}`),
		rrlJSON("speech stream", "/v1/audio/speech/stream", `{"model":"`+m+`","input":"hi","voice":"alloy"}`),
		rrlMultipart(t, "transcriptions", "/v1/audio/transcriptions", m),
		rrlMultipart(t, "translations", "/v1/audio/translations", m),
		rrlJSON("rerank", "/v1/rerank", `{"model":"`+m+`","query":"q","documents":["a","b"]}`),
		rrlJSON("responses", "/v1/responses", `{"model":"`+m+`","input":"hi"}`),
		rrlJSON("messages", "/v1/messages", `{"model":"`+m+`","max_tokens":16,"messages":[{"role":"user","content":"hi"}]}`),
		rrlJSON("count tokens", "/v1/messages/count_tokens", `{"model":"`+m+`","messages":[{"role":"user","content":"hi"}]}`),
		rrlJSON("genai", "/v1beta/models/"+m+":generateContent", `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`),
		rrlJSON("ocr", "/v1/ocr", `{"model":"`+m+`","document":{"type":"document_url","document_url":"https://example.com/a.pdf"}}`),
	}
	search := rrlJSON("search", "/v1/search", `{"search_provider":"no-such-search","query":"q"}`)
	t.Run("search/authenticated", func(t *testing.T) {
		srv, _, entries := rrlGateway(t)
		w := rrlDo(srv, search, rrlKey, "")
		if w.Code < 400 || w.Code == http.StatusUnauthorized {
			t.Fatalf("-> %d %s, want the route-stage refusal", w.Code, w.Body.String())
		}
		if rows := entries(); len(rows) != 0 {
			t.Fatalf("%d rows for a search request, want none (search is not request-logged): %v", len(rows), rows)
		}
	})
	t.Run("search/unauthenticated", func(t *testing.T) {
		srv, _, _ := rrlGateway(t)
		if w := rrlDo(srv, search, rrlBadKey, ""); w.Code != http.StatusUnauthorized {
			t.Fatalf("-> %d %s, want 401", w.Code, w.Body.String())
		}
	})
	for _, req := range reqs {
		t.Run(req.name+"/authenticated", func(t *testing.T) {
			srv, up, entries := rrlGateway(t)
			w := rrlDo(srv, req, rrlKey, "")
			if w.Code < 400 || w.Code == http.StatusUnauthorized {
				t.Fatalf("-> %d %s, want the route-stage refusal", w.Code, w.Body.String())
			}
			if calls := up.snapshot(); len(calls) != 0 {
				t.Fatalf("upstream calls = %q, want none", calls)
			}
			wantCode := ""
			if !strings.HasPrefix(req.path, "/v1/messages") && !strings.HasPrefix(req.path, "/v1beta/") {
				wantCode = r7Code(w)
			}
			rrlOneRefusalRow(t, w, entries(), wantCode)
		})
		t.Run(req.name+"/unauthenticated", func(t *testing.T) {
			srv, _, entries := rrlGateway(t)
			w := rrlDo(srv, req, rrlBadKey, "")
			if w.Code != http.StatusUnauthorized {
				t.Fatalf("-> %d %s, want 401", w.Code, w.Body.String())
			}
			if rows := entries(); len(rows) != 0 {
				t.Fatalf("%d request-log rows for an unauthenticated request, want none: %v", len(rows), rows)
			}
		})
	}
}

// A request served through a provider lock is logged as before, with its
// body: the body is withheld only from a route-stage refusal's row.
func TestRouteRefusalLogLeavesLockedServedRowsAlone(t *testing.T) {
	srv, _, entries := rrlGateway(t)
	w := rrlDo(srv, rrlJSON("chat", "/v1/chat/completions", plChatBody), rrlKey, "openai")
	if w.Code != http.StatusOK {
		t.Fatalf("lock to the org's own openai -> %d %s, want 200", w.Code, w.Body.String())
	}
	rows := entries()
	if len(rows) != 1 {
		t.Fatalf("%d rows, want 1", len(rows))
	}
	var body map[string]any
	if raw, ok := rows[0]["request_body"]; !ok {
		t.Fatalf("served row has no request_body")
	} else if b, err := json.Marshal(raw); err != nil || json.Unmarshal(b, &body) != nil {
		t.Fatalf("served row request_body unreadable: %v", raw)
	}
}

// TH-15424: a key that authenticates but asks for a model outside its
// allowed_models is refused by the auth plugin itself (403
// model_not_permitted). That refusal is a policy refusal of a known key, so
// it gets one row naming the key and its org, which Django needs to ingest
// it (key_org_id) and to fire error.occurred.
func TestRouteRefusalModelNotPermittedGetsOneRow(t *testing.T) {
	for _, req := range []rrlRequest{
		rrlJSON("chat", "/v1/chat/completions", plChatBody),
		rrlJSON("chat stream", "/v1/chat/completions", `{"model":"m-chat","stream":true,"messages":[{"role":"user","content":"hi"}]}`),
		rrlJSON("embeddings", "/v1/embeddings", `{"model":"m-chat","input":"hi"}`),
		rrlJSON("messages", "/v1/messages", `{"model":"m-chat","max_tokens":16,"messages":[{"role":"user","content":"hi"}]}`),
	} {
		t.Run(req.name, func(t *testing.T) {
			srv, up, entries := rrlGateway(t)
			w := rrlDo(srv, req, rrlModelKey, "")
			if w.Code != http.StatusForbidden {
				t.Fatalf("-> %d %s, want 403", w.Code, w.Body.String())
			}
			if calls := up.snapshot(); len(calls) != 0 {
				t.Fatalf("upstream calls = %q, want none", calls)
			}
			wantCode := "model_not_permitted"
			if strings.HasPrefix(req.path, "/v1/messages") {
				wantCode = ""
			}
			row := rrlOneRefusalRow(t, w, entries(), wantCode)
			if row["auth_key_id"] == "" || row["model"] != "m-chat" {
				t.Errorf("row auth_key_id = %v, model = %v; want the key's id and the requested model", row["auth_key_id"], row["model"])
			}
			meta, _ := row["metadata"].(map[string]any)
			if meta["key_org_id"] != rrlOrg {
				t.Errorf("row metadata key_org_id = %v, want %q (metadata %v)", meta["key_org_id"], rrlOrg, meta)
			}
			if meta["auth_key_id"] != row["auth_key_id"] {
				t.Errorf("row metadata auth_key_id = %v, want %v", meta["auth_key_id"], row["auth_key_id"])
			}
		})
	}
}

// A key past its expires_at does not authenticate, whatever its model list:
// 401 and no row, even for a model the key could not use anyway.
func TestRouteRefusalExpiredKeyGetsNoRow(t *testing.T) {
	srv, up, entries := rrlGateway(t)
	w := rrlDo(srv, rrlJSON("chat", "/v1/chat/completions", plChatBody), rrlExpKey, "")
	if w.Code != http.StatusUnauthorized {
		t.Fatalf("-> %d %s, want 401", w.Code, w.Body.String())
	}
	if calls := up.snapshot(); len(calls) != 0 {
		t.Fatalf("upstream calls = %q, want none", calls)
	}
	if rows := entries(); len(rows) != 0 {
		t.Fatalf("%d request-log rows for an expired key, want none: %v", len(rows), rows)
	}
}

// A route-stage refusal that gets a row is counted in the request metrics
// too: agentcc_requests_total with status "error" and agentcc_errors_total,
// for the model asked for. One that gets no row (a key that does not
// authenticate) is not counted either.
func TestRouteRefusalIsCountedInMetrics(t *testing.T) {
	// The provider label is whatever the route stage had chosen when it
	// refused: none for a missing locked provider, the model's for a key
	// refused it.
	requests := regexp.MustCompile(`(?m)^agentcc_requests_total\{model="m-chat",provider="[^"]*",status="error",status_class="4xx",status_code="(403|404)"\} 1$`)
	errors := regexp.MustCompile(`(?m)^agentcc_errors_total\{model="m-chat",provider="[^"]*",status_class="4xx",status_code="(403|404)"\} 1$`)
	for _, tc := range []struct {
		name, key, lock string
		counted         bool
	}{
		{"model not permitted", rrlModelKey, "", true},
		{"lock to a missing provider", rrlKey, "nope", true},
		{"unauthenticated", rrlBadKey, "nope", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			srv, _, _, reg := rrlGatewayWithMetrics(t)
			w := rrlDo(srv, rrlJSON("chat", "/v1/chat/completions", plChatBody), tc.key, tc.lock)
			if w.Code < 400 {
				t.Fatalf("-> %d %s, want a refusal", w.Code, w.Body.String())
			}
			out := reg.Render()
			for _, re := range []*regexp.Regexp{requests, errors} {
				if got := re.MatchString(out); got != tc.counted {
					t.Errorf("metrics match %s = %v, want %v; metrics:\n%s", re, got, tc.counted, out)
				}
			}
		})
	}
}
