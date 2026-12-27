package server

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	ratelimitplugin "github.com/futureagi/agentcc-gateway/internal/plugins/ratelimit"
)

func TestPeekTopLevelModel(t *testing.T) {
	for _, tc := range []struct {
		name      string
		body      string
		wantModel string
		wantOK    bool
		wantValid bool
	}{
		{
			name:      "standard chat",
			body:      `{"model":"gpt-4o","messages":[{"role":"user","content":"hi"}]}`,
			wantModel: "gpt-4o",
			wantOK:    true,
			wantValid: true,
		},
		{
			name:      "model after nested messages and escaped quotes",
			body:      `{"messages":[{"role":"user","content":"{\"model\":\"nested\"} \"quoted\""},{"role":"assistant","content":"ok"}],"model":"claude-sonnet"}`,
			wantModel: "claude-sonnet",
			wantOK:    true,
			wantValid: true,
		},
		{
			name:      "duplicate model last wins",
			body:      `{"model":"gpt-4o","messages":[],"model":"o3-mini"}`,
			wantModel: "o3-mini",
			wantOK:    true,
			wantValid: true,
		},
		{
			name:      "unicode escaped key and value",
			body:      `{"\u006dodel":"gpt-\u0034o"}`,
			wantModel: "gpt-4o",
			wantOK:    true,
			wantValid: true,
		},
		{
			name:      "missing model",
			body:      `{"messages":[{"role":"user","content":"hi"}]}`,
			wantOK:    false,
			wantValid: true,
		},
		{
			name:      "non-string model",
			body:      `{"model":123,"messages":[]}`,
			wantOK:    false,
			wantValid: false,
		},
		{
			name:      "non-string model followed by string model",
			body:      `{"model":0,"model":"gpt-4o-mini"}`,
			wantOK:    false,
			wantValid: false,
		},
		{
			name:      "object model followed by string model",
			body:      `{"model":{},"model":"gpt-4o-mini"}`,
			wantOK:    false,
			wantValid: false,
		},
		{
			name:      "malformed json",
			body:      `{"model":"gpt-4o","messages":[`,
			wantOK:    false,
			wantValid: false,
		},
		{
			name:      "trailing garbage",
			body:      `{"model":"gpt-4o"} trailing`,
			wantOK:    false,
			wantValid: false,
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			got, ok, valid := peekTopLevelModel([]byte(tc.body))
			if ok != tc.wantOK || got != tc.wantModel || valid != tc.wantValid {
				t.Fatalf("peekTopLevelModel(%s) = (%q, %v, %v), want (%q, %v, %v)", tc.body, got, ok, valid, tc.wantModel, tc.wantOK, tc.wantValid)
			}
		})
	}
}

type failOnReadBody struct {
	t *testing.T
}

func (f *failOnReadBody) Read([]byte) (int, error) {
	f.t.Helper()
	f.t.Error("request body was read despite pre-decode RPM refusal")
	return 0, errors.New("unexpected body read")
}

func (f *failOnReadBody) Close() error { return nil }

func TestPreDecodeRefusesDisallowedModelAndRateLimitedBeforeDecode(t *testing.T) {
	const (
		restrictedKey = "sk-predecode-restricted"
		rpmOnlyKey    = "sk-predecode-rpm-only"
	)
	keyStore := auth.NewKeyStore(config.AuthConfig{
		Enabled: true,
		Keys: []config.AuthKeyConfig{
			{
				Name:         "restricted",
				Key:          restrictedKey,
				Owner:        "fixture",
				Models:       []string{"gpt-4o"},
				RateLimitRPM: 1,
			},
			{
				Name:         "rpm-only",
				Key:          rpmOnlyKey,
				Owner:        "fixture",
				RateLimitRPM: 1,
			},
		},
	})
	rl := ratelimitplugin.New(config.RateLimitConfig{Enabled: true}, keyStore, nil)
	t.Cleanup(rl.Stop)
	engine := pipeline.NewEngine(rl)

	decoded := 0
	next := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		decoded++
		w.WriteHeader(http.StatusOK)
	})
	handler := middleware.KeyAuth(keyStore, true, nil, "/v1/")(
		waitToDecode(nil, 10<<20, checksOfCaller(engine), preDecodeRefusal(engine, keyStore, nil))(next),
	)

	send := func(rawKey, body string) *httptest.ResponseRecorder {
		req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", bytes.NewBufferString(body))
		req.Header.Set("Authorization", "Bearer "+rawKey)
		req.Header.Set("Content-Type", "application/json")
		w := httptest.NewRecorder()
		handler.ServeHTTP(w, req)
		return w
	}

	// 1. Disallowed model is refused with 403 before reaching the handler.
	largeDisallowed := `{"messages":[` + strings.Repeat(`{"role":"user","content":"x"},`, 200) + `{"role":"user","content":"end"}],"model":"claude-3"}`
	w := send(restrictedKey, largeDisallowed)
	if w.Code != http.StatusForbidden {
		t.Fatalf("disallowed model status = %d, want 403; body=%s", w.Code, w.Body.String())
	}
	if decoded != 0 {
		t.Fatalf("disallowed model reached handler decode (%d calls)", decoded)
	}
	var errResp models.ErrorResponse
	if err := json.Unmarshal(w.Body.Bytes(), &errResp); err != nil || errResp.Error.Code != "model_not_permitted" {
		t.Fatalf("unexpected 403 body: %s", w.Body.String())
	}

	// 2. model="auto" is never falsely refused before routing, even when the key
	//    has AllowedModels.
	w = send(restrictedKey, `{"model":"auto","messages":[{"role":"user","content":"hi"}]}`)
	if w.Code != http.StatusOK || decoded != 1 {
		t.Fatalf("model=auto should pass pre-decode to router: status=%d decoded=%d", w.Code, decoded)
	}

	// 3. Malformed JSON falls through to the handler so 400 invalid_json order is preserved.
	w = send(restrictedKey, `{"model":"claude-3","messages":[`)
	if w.Code != http.StatusOK || decoded != 2 {
		t.Fatalf("malformed json should fall through to handler: status=%d decoded=%d", w.Code, decoded)
	}

	// 4. Exhaust restrictedKey's RPM=1 through the plugin, then verify:
	//    - an allowed model is refused 429 before decode;
	//    - a disallowed model still gets 403 (403 keeps precedence over 429);
	//    - malformed JSON still falls through to handler (400, not 429).
	rk := keyStore.Lookup(restrictedKey)
	rc := models.AcquireRequestContext()
	rc.Metadata["auth_key_id"] = rk.ID
	if res := rl.ProcessRequest(context.Background(), rc); res.Error != nil {
		t.Fatalf("first RPM slot unexpectedly refused: %v", res.Error)
	}
	rc.Release()

	w = send(restrictedKey, `{"model":"gpt-4o","messages":[{"role":"user","content":"hi"}]}`)
	if w.Code != http.StatusTooManyRequests {
		t.Fatalf("rate-limited allowed model status = %d, want 429; body=%s", w.Code, w.Body.String())
	}
	if decoded != 2 {
		t.Fatalf("rate-limited request reached handler decode (%d calls)", decoded)
	}
	if w.Header().Get("Retry-After") == "" || w.Header().Get("x-ratelimit-limit-requests") != "1" {
		t.Fatalf("missing rate-limit headers on pre-decode 429: %v", w.Header())
	}

	w = send(restrictedKey, `{"model":"claude-3","messages":[{"role":"user","content":"hi"}]}`)
	if w.Code != http.StatusForbidden {
		t.Fatalf("disallowed model while rate-limited status = %d, want 403; body=%s", w.Code, w.Body.String())
	}
	if decoded != 2 {
		t.Fatalf("disallowed model while rate-limited reached handler decode (%d calls)", decoded)
	}

	w = send(restrictedKey, `{"model":"gpt-4o","messages":[`)
	if w.Code != http.StatusOK || decoded != 3 {
		t.Fatalf("malformed json while rate-limited on AllowedModels key should fall through: status=%d decoded=%d", w.Code, decoded)
	}

	// 5. /v1/messages pre-decode refusals use the Anthropic error envelope.
	anthReq := httptest.NewRequest(http.MethodPost, "/v1/messages", bytes.NewBufferString(`{"model":"claude-3","messages":[{"role":"user","content":"hi"}]}`))
	anthReq.Header.Set("Authorization", "Bearer "+restrictedKey)
	anthReq.Header.Set("Content-Type", "application/json")
	w = httptest.NewRecorder()
	handler.ServeHTTP(w, anthReq)
	if w.Code != http.StatusForbidden {
		t.Fatalf("/v1/messages disallowed model status = %d, want 403; body=%s", w.Code, w.Body.String())
	}
	var anthEnv struct {
		Type string `json:"type"`
	}
	if err := json.Unmarshal(w.Body.Bytes(), &anthEnv); err != nil || anthEnv.Type != "error" {
		t.Fatalf("/v1/messages 403 did not use Anthropic error envelope: %s", w.Body.String())
	}

	// 6. Key without AllowedModels over its RPM=1 is refused 429 before r.Body is even read.
	okKey := keyStore.Lookup(rpmOnlyKey)
	rc2 := models.AcquireRequestContext()
	rc2.Metadata["auth_key_id"] = okKey.ID
	if res := rl.ProcessRequest(context.Background(), rc2); res.Error != nil {
		t.Fatalf("first RPM slot for rpm-only key refused: %v", res.Error)
	}
	rc2.Release()

	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", &failOnReadBody{t: t})
	req.Header.Set("Authorization", "Bearer "+rpmOnlyKey)
	req.Header.Set("Content-Type", "application/json")
	w = httptest.NewRecorder()
	handler.ServeHTTP(w, req)
	if w.Code != http.StatusTooManyRequests {
		t.Fatalf("rpm-only key over limit status = %d, want 429; body=%s", w.Code, w.Body.String())
	}
	if decoded != 3 {
		t.Fatalf("rpm-only rate-limited request reached handler decode (%d calls)", decoded)
	}
}
