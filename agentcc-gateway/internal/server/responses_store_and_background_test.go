package server

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	authpkg "github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/responses"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

type stubResponsesProvider struct {
	id       string
	host     string
	respBody []byte
	stream   string
	calls    int
}

func (p *stubResponsesProvider) ID() string          { return p.id }
func (p *stubResponsesProvider) BaseURLHost() string { return p.host }
func (p *stubResponsesProvider) ChatCompletion(context.Context, *models.ChatCompletionRequest) (*models.ChatCompletionResponse, error) {
	return nil, nil
}
func (p *stubResponsesProvider) StreamChatCompletion(context.Context, *models.ChatCompletionRequest) (<-chan models.StreamChunk, <-chan error) {
	return nil, nil
}
func (p *stubResponsesProvider) ListModels(context.Context) ([]models.ModelObject, error) {
	return nil, nil
}
func (p *stubResponsesProvider) HealthCheck(context.Context) error { return nil }
func (p *stubResponsesProvider) Close() error                      { return nil }
func (p *stubResponsesProvider) CreateResponse(_ context.Context, _ []byte) ([]byte, int, error) {
	p.calls++
	return p.respBody, http.StatusOK, nil
}
func (p *stubResponsesProvider) StreamResponse(context.Context, []byte) (io.ReadCloser, int, error) {
	p.calls++
	if p.stream != "" {
		return io.NopCloser(strings.NewReader(p.stream)), http.StatusOK, nil
	}
	return nil, http.StatusNotImplemented, nil
}
func (p *stubResponsesProvider) GetResponse(context.Context, string) ([]byte, int, error) {
	return p.respBody, http.StatusOK, nil
}

type responsesTestHarness struct {
	h        *Handlers
	keyStore *authpkg.KeyStore
}

func (rt *responsesTestHarness) serve(fn http.HandlerFunc, rec *httptest.ResponseRecorder, req *http.Request) {
	middleware.KeyAuth(rt.keyStore, true, nil)(fn).ServeHTTP(rec, req)
}

func newResponsesTestHandlers(t *testing.T, p providers.Provider, model string) (*responsesTestHarness, string, string) {
	t.Helper()
	reg, err := providers.NewRegistry(config.DefaultConfig())
	if err != nil {
		t.Fatalf("NewRegistry: %v", err)
	}
	reg.RegisterProvider(p.ID(), p, []string{model})
	engine := pipeline.NewEngine()
	keyStore := authpkg.NewKeyStore(config.AuthConfig{Enabled: true})
	kA, orgAKey := keyStore.Create("org-a", "owner", nil, nil, map[string]string{"org_id": "org-a"}, "off")
	kA.KeyType = "internal"
	kB, orgBKey := keyStore.Create("org-b", "owner", nil, nil, map[string]string{"org_id": "org-b"}, "off")
	kB.KeyType = "internal"

	h := NewHandlers(reg, engine, 1<<20, 5*time.Second, 10*time.Second, nil, nil, nil, nil, nil, nil, nil, nil, config.StreamingGuardrailConfig{}, nil, tenant.NewStore(), nil, keyStore)
	h.responsesStore = responses.NewStore(responses.DefaultResponseTTL)
	return &responsesTestHarness{h: h, keyStore: keyStore}, orgAKey, orgBKey
}

func TestResponses_StoresEvenWhenUpstreamEchoesStoreFalseAndRespectsCallerOptOut(t *testing.T) {
	t.Parallel()

	upstream := &stubResponsesProvider{
		id:   "openrouter",
		host: "openrouter.ai",
		respBody: []byte(`{
			"id": "resp-or-123",
			"object": "response",
			"status": "completed",
			"store": false,
			"output": [{"type":"message","role":"assistant","content":[{"type":"output_text","text":"hello"}]}]
		}`),
	}
	h, orgAKey, orgBKey := newResponsesTestHandlers(t, upstream, "openai/gpt-4o-mini")

	// 1. Create without store:false -> gateway stores it in org-a's store even though upstream echoed store:false.
	createReq := httptest.NewRequest(http.MethodPost, "/v1/responses", bytes.NewBufferString(`{"model":"openai/gpt-4o-mini","input":"hi"}`))
	createReq.Header.Set("Authorization", "Bearer "+orgAKey)
	createRec := httptest.NewRecorder()
	h.serve(h.h.CreateResponse, createRec, createReq)
	if createRec.Code != http.StatusOK {
		t.Fatalf("create status = %d, want 200; body=%s", createRec.Code, createRec.Body.String())
	}

	if !strings.Contains(createRec.Body.String(), `"store": true`) {
		t.Errorf("create body = %s, want store true: the gateway keeps the response", createRec.Body.String())
	}

	// 2. GET by same org returns 200.
	getReq := httptest.NewRequest(http.MethodGet, "/v1/responses/resp-or-123?id=resp-or-123", nil)
	getReq.Header.Set("Authorization", "Bearer "+orgAKey)
	getRec := httptest.NewRecorder()
	h.serve(h.h.GetResponse, getRec, getReq)
	if getRec.Code != http.StatusOK {
		t.Fatalf("same-org GET status = %d, want 200; body=%s", getRec.Code, getRec.Body.String())
	}

	// 3. GET by another org returns 404.
	getOther := httptest.NewRequest(http.MethodGet, "/v1/responses/resp-or-123?id=resp-or-123", nil)
	getOther.Header.Set("Authorization", "Bearer "+orgBKey)
	getOtherRec := httptest.NewRecorder()
	h.serve(h.h.GetResponse, getOtherRec, getOther)
	if getOtherRec.Code != http.StatusNotFound {
		t.Fatalf("cross-org GET status = %d, want 404", getOtherRec.Code)
	}

	// 4. DELETE by same org returns 200 and removes it.
	delReq := httptest.NewRequest(http.MethodDelete, "/v1/responses/resp-or-123?id=resp-or-123", nil)
	delReq.Header.Set("Authorization", "Bearer "+orgAKey)
	delRec := httptest.NewRecorder()
	h.serve(h.h.DeleteResponse, delRec, delReq)
	if delRec.Code != http.StatusOK {
		t.Fatalf("same-org DELETE status = %d, want 200; body=%s", delRec.Code, delRec.Body.String())
	}

	// 5. Caller explicit store:false opts out of gateway storage.
	upstream.respBody = []byte(`{"id":"resp-zdr-456","object":"response","status":"completed","output":[]}`)
	zdrReq := httptest.NewRequest(http.MethodPost, "/v1/responses", bytes.NewBufferString(`{"model":"openai/gpt-4o-mini","input":"hi","store":false}`))
	zdrReq.Header.Set("Authorization", "Bearer "+orgAKey)
	zdrRec := httptest.NewRecorder()
	h.serve(h.h.CreateResponse, zdrRec, zdrReq)
	if zdrRec.Code != http.StatusOK {
		t.Fatalf("store:false create status = %d, want 200", zdrRec.Code)
	}
	getZdr := httptest.NewRequest(http.MethodGet, "/v1/responses/resp-zdr-456?id=resp-zdr-456", nil)
	getZdr.Header.Set("Authorization", "Bearer "+orgAKey)
	getZdrRec := httptest.NewRecorder()
	h.serve(h.h.GetResponse, getZdrRec, getZdr)
	if getZdrRec.Code != http.StatusNotFound {
		t.Fatalf("caller store:false response should not be stored, got status %d", getZdrRec.Code)
	}
}

func TestResponses_BackgroundTrueWhereItIsNotSupported(t *testing.T) {
	t.Parallel()

	t.Run("openrouter refuses background=true before calling upstream", func(t *testing.T) {
		upstream := &stubResponsesProvider{
			id:       "openrouter",
			host:     "openrouter.ai",
			respBody: []byte(`{"id":"resp-1","object":"response","status":"completed","background":false,"output":[]}`),
		}
		h, orgAKey, _ := newResponsesTestHandlers(t, upstream, "openai/gpt-4o-mini")
		req := httptest.NewRequest(http.MethodPost, "/v1/responses", bytes.NewBufferString(`{"model":"openai/gpt-4o-mini","input":"hi","background":true}`))
		req.Header.Set("Authorization", "Bearer "+orgAKey)
		rec := httptest.NewRecorder()
		h.serve(h.h.CreateResponse, rec, req)

		if rec.Code != http.StatusBadRequest {
			t.Fatalf("status = %d, want 400; body=%s", rec.Code, rec.Body.String())
		}
		if upstream.calls != 0 {
			t.Errorf("upstream calls = %d, want 0 (refuse before calling openrouter)", upstream.calls)
		}
		if !strings.Contains(rec.Body.String(), "background_not_supported") {
			t.Errorf("body = %s, want code background_not_supported", rec.Body.String())
		}
	})

	t.Run("generic proxy that echoes background=false returns completed response with fallback header", func(t *testing.T) {
		upstream := &stubResponsesProvider{
			id:       "custom-proxy",
			host:     "proxy.example.com",
			respBody: []byte(`{"id":"resp-2","object":"response","status":"completed","background":false,"output":[]}`),
		}
		h, orgAKey, _ := newResponsesTestHandlers(t, upstream, "gpt-4o-mini")
		req := httptest.NewRequest(http.MethodPost, "/v1/responses", bytes.NewBufferString(`{"model":"gpt-4o-mini","input":"hi","background":true}`))
		req.Header.Set("Authorization", "Bearer "+orgAKey)
		rec := httptest.NewRecorder()
		h.serve(h.h.CreateResponse, rec, req)

		if rec.Code != http.StatusOK {
			t.Fatalf("status = %d, want 200; body=%s", rec.Code, rec.Body.String())
		}
		if upstream.calls != 1 {
			t.Errorf("upstream calls = %d, want 1", upstream.calls)
		}
		if got := rec.Header().Get("X-AgentCC-Background-Fallback"); got != "synchronous" {
			t.Errorf("X-AgentCC-Background-Fallback = %q, want %q", got, "synchronous")
		}
		var out map[string]any
		if err := json.Unmarshal(rec.Body.Bytes(), &out); err != nil {
			t.Fatalf("decode: %v", err)
		}
		if out["id"] != "resp-2" || out["status"] != "completed" || out["background"] != false {
			t.Fatalf("unexpected response body: %v", out)
		}
	})

	// Groq has no work in the background. It answers such a request at once, and says
	// background false or nothing about it.
	for _, echo := range []string{`"background":false,`, ``} {
		t.Run("groq answers background=true at once, "+echo, func(t *testing.T) {
			upstream := &stubResponsesProvider{id: "fast", host: "api.groq.com",
				respBody: []byte(`{"id":"resp_groq","object":"response","status":"completed",` + echo + `"output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"hello"}]}]}`)}
			h, orgAKey, _ := newResponsesTestHandlers(t, upstream, "openai/gpt-oss-20b")
			ask := func(method, path, body string, fn http.HandlerFunc) *httptest.ResponseRecorder {
				req := httptest.NewRequest(method, path, bytes.NewBufferString(body))
				req.Header.Set("Authorization", "Bearer "+orgAKey)
				rec := httptest.NewRecorder()
				h.serve(fn, rec, req)
				return rec
			}
			rec := ask(http.MethodPost, "/v1/responses", `{"model":"openai/gpt-oss-20b","input":"hi","background":true}`, h.h.CreateResponse)
			if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"text":"hello"`) || upstream.calls != 1 {
				t.Fatalf("answer = %d %s after %d calls, want 200 after 1", rec.Code, rec.Body.String(), upstream.calls)
			}
			if got := rec.Header().Get("X-AgentCC-Background-Fallback"); got != "synchronous" {
				t.Errorf("X-AgentCC-Background-Fallback = %q, want synchronous", got)
			}
			// A client that polls for it finds it finished.
			rec = ask(http.MethodGet, "/v1/responses/resp_groq?id=resp_groq", "", h.h.GetResponse)
			if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), `"status":"completed"`) {
				t.Errorf("poll = %d %s, want the completed response", rec.Code, rec.Body.String())
			}
		})
	}

	for host, want := range map[string]string{"api.groq.com": "synchronous", "api.openai.com": ""} {
		t.Run("a background stream of "+host, func(t *testing.T) {
			upstream := &stubResponsesProvider{id: "fast", host: host,
				stream: "event: response.completed\ndata: {\"type\":\"response.completed\",\"response\":{\"id\":\"resp_s\",\"status\":\"completed\",\"output\":[]}}\n\n"}
			h, orgAKey, _ := newResponsesTestHandlers(t, upstream, "openai/gpt-oss-20b")
			req := httptest.NewRequest(http.MethodPost, "/v1/responses", bytes.NewBufferString(`{"model":"openai/gpt-oss-20b","input":"hi","background":true,"stream":true}`))
			req.Header.Set("Authorization", "Bearer "+orgAKey)
			rec := httptest.NewRecorder()
			h.serve(h.h.CreateResponse, rec, req)
			if rec.Code != http.StatusOK || !strings.Contains(rec.Body.String(), "response.completed") || upstream.calls != 1 {
				t.Fatalf("answer = %d %s after %d calls, want 200 after 1", rec.Code, rec.Body.String(), upstream.calls)
			}
			if got := rec.Header().Get("X-AgentCC-Background-Fallback"); got != want {
				t.Errorf("X-AgentCC-Background-Fallback = %q, want %q", got, want)
			}
		})
	}

	t.Run("provider that honors background=true succeeds", func(t *testing.T) {
		upstream := &stubResponsesProvider{
			id:       "openai",
			host:     "api.openai.com",
			respBody: []byte(`{"id":"resp-bg-3","object":"response","status":"queued","background":true,"output":[]}`),
		}
		h, orgAKey, _ := newResponsesTestHandlers(t, upstream, "gpt-4o-mini")
		req := httptest.NewRequest(http.MethodPost, "/v1/responses", bytes.NewBufferString(`{"model":"gpt-4o-mini","input":"hi","background":true}`))
		req.Header.Set("Authorization", "Bearer "+orgAKey)
		rec := httptest.NewRecorder()
		h.serve(h.h.CreateResponse, rec, req)

		if rec.Code != http.StatusOK {
			t.Fatalf("status = %d, want 200; body=%s", rec.Code, rec.Body.String())
		}
		if got := rec.Header().Get("X-AgentCC-Background-Fallback"); got != "" {
			t.Errorf("unexpected X-AgentCC-Background-Fallback = %q when background=true honored", got)
		}
		var out map[string]any
		if err := json.Unmarshal(rec.Body.Bytes(), &out); err != nil {
			t.Fatalf("decode: %v", err)
		}
		if out["status"] != "queued" || out["background"] != true {
			t.Fatalf("unexpected response body: %v", out)
		}
	})
}

// Only the value of store changes: every other byte of the upstream's answer,
// its spacing and its nested store fields included, is what the client gets.
func TestSetResponseStoreKeepsEveryOtherByte(t *testing.T) {
	for _, c := range []struct{ body, want string }{
		{`{"id":"r","store" : false , "n":1e3}`, `{"id":"r","store" : true , "n":1e3}`},
		{`{"id":"r","a":{"store":false},"t":"<b>","store":false}`, `{"id":"r","a":{"store":false},"t":"<b>","store":true}`},
		{`{"id":"r"}`, `{"store":true,"id":"r"}`},
		{`{}`, `{"store":true}`},
		{`[1]`, `[1]`},
		{`{"id":`, `{"id":`},
	} {
		if got := string(setResponseStore([]byte(c.body), true)); got != c.want {
			t.Errorf("setResponseStore(%s) = %s, want %s", c.body, got, c.want)
		}
	}
}
