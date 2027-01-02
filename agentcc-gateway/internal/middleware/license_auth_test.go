package middleware

import (
	"crypto"
	"crypto/rand"
	"crypto/rsa"
	"crypto/sha256"
	"crypto/x509"
	"encoding/base64"
	"encoding/json"
	"encoding/pem"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestLicenseAuthAcceptsScopedManagedToken(t *testing.T) {
	privateKey, publicPEM := testRSAKeyPair(t)
	token := signTestLicenseToken(t, privateKey, licenseClaims{
		LicenseID:  "lic_test",
		InstanceID: "inst_test",
		Scope:      "enterprise",
		Services:   []string{"turing"},
		Models:     []string{"turing_small"},
		ExpiresAt:  time.Now().Add(time.Hour).Unix(),
		JTI:        "tok_test",
	})

	called := false
	handler := LicenseAuth(config.LicenseAuthConfig{Enabled: true, PublicKey: publicPEM}, nil)(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		called = true
		if !IsLicenseAuthorized(r.Context()) {
			t.Fatal("request context was not marked license-authorized")
		}
		w.WriteHeader(http.StatusNoContent)
	}))

	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{"model":"turing_small"}`))
	req.Header.Set("Authorization", "Bearer "+token)
	rr := httptest.NewRecorder()

	handler.ServeHTTP(rr, req)

	if !called {
		t.Fatal("handler was not called")
	}
	if rr.Code != http.StatusNoContent {
		t.Fatalf("expected 204, got %d", rr.Code)
	}
}

func TestLicenseAuthRejectsModelOutsideScope(t *testing.T) {
	privateKey, publicPEM := testRSAKeyPair(t)
	token := signTestLicenseToken(t, privateKey, licenseClaims{
		LicenseID:  "lic_test",
		InstanceID: "inst_test",
		Scope:      "enterprise",
		Services:   []string{"turing"},
		Models:     []string{"turing_small"},
		ExpiresAt:  time.Now().Add(time.Hour).Unix(),
		JTI:        "tok_test",
	})

	handler := LicenseAuth(config.LicenseAuthConfig{Enabled: true, PublicKey: publicPEM}, nil)(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		t.Fatal("handler should not be called")
	}))

	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{"model":"turing_large"}`))
	req.Header.Set("Authorization", "Bearer "+token)
	rr := httptest.NewRecorder()

	handler.ServeHTTP(rr, req)

	if rr.Code != http.StatusForbidden {
		t.Fatalf("expected 403, got %d", rr.Code)
	}
}

func TestLicenseAuthRejectsServiceOutsideScope(t *testing.T) {
	privateKey, publicPEM := testRSAKeyPair(t)
	token := signTestLicenseToken(t, privateKey, licenseClaims{
		LicenseID:  "lic_test",
		InstanceID: "inst_test",
		Scope:      "enterprise",
		Services:   []string{"falcon"},
		Models:     []string{"turing_small"},
		ExpiresAt:  time.Now().Add(time.Hour).Unix(),
		JTI:        "tok_test",
	})

	handler := LicenseAuth(config.LicenseAuthConfig{Enabled: true, PublicKey: publicPEM}, nil)(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		t.Fatal("handler should not be called")
	}))

	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{"model":"turing_small"}`))
	req.Header.Set("Authorization", "Bearer "+token)
	rr := httptest.NewRecorder()

	handler.ServeHTTP(rr, req)

	if rr.Code != http.StatusForbidden {
		t.Fatalf("expected 403, got %d", rr.Code)
	}
}

func TestLicenseAuthRejectsOssScopeForManagedModel(t *testing.T) {
	privateKey, publicPEM := testRSAKeyPair(t)
	token := signTestLicenseToken(t, privateKey, licenseClaims{
		LicenseID:  "lic_test",
		InstanceID: "inst_test",
		Scope:      "oss",
		Services:   []string{"turing"},
		Models:     []string{"turing_small"},
		ExpiresAt:  time.Now().Add(time.Hour).Unix(),
		JTI:        "tok_test",
	})

	handler := LicenseAuth(config.LicenseAuthConfig{Enabled: true, PublicKey: publicPEM}, nil)(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		t.Fatal("handler should not be called")
	}))

	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{"model":"turing_small"}`))
	req.Header.Set("Authorization", "Bearer "+token)
	rr := httptest.NewRecorder()

	handler.ServeHTTP(rr, req)

	if rr.Code != http.StatusUnauthorized {
		t.Fatalf("expected 401, got %d", rr.Code)
	}
}

func TestLicenseAuthRejectsExpiredTokenForManagedModel(t *testing.T) {
	privateKey, publicPEM := testRSAKeyPair(t)
	token := signTestLicenseToken(t, privateKey, licenseClaims{
		LicenseID:  "lic_test",
		InstanceID: "inst_test",
		Scope:      "enterprise",
		Services:   []string{"turing"},
		Models:     []string{"turing_small"},
		ExpiresAt:  time.Now().Add(-time.Minute).Unix(),
		JTI:        "tok_test",
	})

	handler := LicenseAuth(config.LicenseAuthConfig{Enabled: true, PublicKey: publicPEM}, nil)(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		t.Fatal("handler should not be called")
	}))

	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{"model":"turing_small"}`))
	req.Header.Set("Authorization", "Bearer "+token)
	rr := httptest.NewRecorder()

	handler.ServeHTTP(rr, req)

	if rr.Code != http.StatusUnauthorized {
		t.Fatalf("expected 401, got %d", rr.Code)
	}
}

func TestLicenseAuthRejectsMissingTokenForManagedModel(t *testing.T) {
	_, publicPEM := testRSAKeyPair(t)
	handler := LicenseAuth(config.LicenseAuthConfig{Enabled: true, PublicKey: publicPEM}, nil)(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		t.Fatal("handler should not be called")
	}))

	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{"model":"turing_small"}`))
	rr := httptest.NewRecorder()

	handler.ServeHTTP(rr, req)

	if rr.Code != http.StatusUnauthorized {
		t.Fatalf("expected 401, got %d", rr.Code)
	}
}

func TestLicenseAuthRejectsInvalidTokenForManagedModel(t *testing.T) {
	_, publicPEM := testRSAKeyPair(t)
	handler := LicenseAuth(config.LicenseAuthConfig{Enabled: true, PublicKey: publicPEM}, nil)(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		t.Fatal("handler should not be called")
	}))

	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{"model":"protect_flash"}`))
	req.Header.Set("Authorization", "Bearer not.a.jwt")
	rr := httptest.NewRecorder()

	handler.ServeHTTP(rr, req)

	if rr.Code != http.StatusUnauthorized {
		t.Fatalf("expected 401, got %d", rr.Code)
	}
}

func TestLicenseAuthFailsClosedWithoutVerificationKey(t *testing.T) {
	tests := []struct {
		name      string
		publicKey string
	}{
		{name: "missing key"},
		{name: "malformed key", publicKey: "not-pem"},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			handler := LicenseAuth(config.LicenseAuthConfig{
				Enabled:   true,
				PublicKey: tt.publicKey,
			}, nil)(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				t.Fatal("handler should not be called")
			}))

			req := httptest.NewRequest(http.MethodGet, "/v1/models", nil)
			rr := httptest.NewRecorder()

			handler.ServeHTTP(rr, req)

			if rr.Code != http.StatusServiceUnavailable {
				t.Fatalf("expected 503, got %d", rr.Code)
			}
		})
	}
}

func TestLicenseAuthRejectsManagedTokenOnOtherEndpoint(t *testing.T) {
	privateKey, publicPEM := testRSAKeyPair(t)
	token := signTestLicenseToken(t, privateKey, licenseClaims{
		LicenseID:  "lic_test",
		InstanceID: "inst_test",
		Scope:      "enterprise",
		Services:   []string{"turing"},
		Models:     []string{"turing_small"},
		ExpiresAt:  time.Now().Add(time.Hour).Unix(),
		JTI:        "tok_test",
	})
	handler := LicenseAuth(config.LicenseAuthConfig{Enabled: true, PublicKey: publicPEM}, nil)(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		t.Fatal("handler should not be called")
	}))

	req := httptest.NewRequest(http.MethodGet, "/v1/models", nil)
	req.Header.Set("Authorization", "Bearer "+token)
	rr := httptest.NewRecorder()

	handler.ServeHTTP(rr, req)

	if rr.Code != http.StatusForbidden {
		t.Fatalf("expected 403, got %d", rr.Code)
	}
}

func TestLicenseAuthRejectsExplicitlyListedNonManagedModel(t *testing.T) {
	privateKey, publicPEM := testRSAKeyPair(t)
	token := signTestLicenseToken(t, privateKey, licenseClaims{
		LicenseID:  "lic_test",
		InstanceID: "inst_test",
		Scope:      "enterprise",
		Services:   []string{"turing"},
		Models:     []string{"gpt-4o"},
		ExpiresAt:  time.Now().Add(time.Hour).Unix(),
		JTI:        "tok_test",
	})
	handler := LicenseAuth(config.LicenseAuthConfig{Enabled: true, PublicKey: publicPEM}, nil)(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		t.Fatal("handler should not be called")
	}))

	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{"model":"gpt-4o"}`))
	req.Header.Set("Authorization", "Bearer "+token)
	rr := httptest.NewRecorder()

	handler.ServeHTTP(rr, req)

	if rr.Code != http.StatusForbidden {
		t.Fatalf("expected 403, got %d", rr.Code)
	}
}

func TestLicenseAuthPassesInternalAPIKeyToNextMiddleware(t *testing.T) {
	_, publicPEM := testRSAKeyPair(t)
	called := false
	handler := LicenseAuth(config.LicenseAuthConfig{Enabled: true, PublicKey: publicPEM}, nil)(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		called = true
		if IsLicenseAuthorized(r.Context()) {
			t.Fatal("internal API key must not be marked license-authorized")
		}
		w.WriteHeader(http.StatusNoContent)
	}))

	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{"model":"turing_small"}`))
	req.Header.Set("Authorization", "Bearer fi-internal-test")
	rr := httptest.NewRecorder()

	handler.ServeHTTP(rr, req)

	if !called {
		t.Fatal("next middleware was not called")
	}
	if rr.Code != http.StatusNoContent {
		t.Fatalf("expected 204, got %d", rr.Code)
	}
}

func TestLicenseAuthRejectsInvalidIdentityClaims(t *testing.T) {
	privateKey, publicPEM := testRSAKeyPair(t)
	tests := []struct {
		name   string
		mutate func(*licenseClaims)
	}{
		{name: "wrong issuer", mutate: func(c *licenseClaims) { c.Issuer = "https://evil.example" }},
		{name: "wrong audience", mutate: func(c *licenseClaims) { c.Audience = "other-gateway" }},
		{name: "wrong type", mutate: func(c *licenseClaims) { c.Type = "other-token" }},
		{name: "future not-before", mutate: func(c *licenseClaims) { c.NotBefore = time.Now().Add(time.Hour).Unix() }},
		{name: "missing license id", mutate: func(c *licenseClaims) { c.LicenseID = "" }},
		{name: "missing instance id", mutate: func(c *licenseClaims) { c.InstanceID = "" }},
		{name: "missing jti", mutate: func(c *licenseClaims) { c.JTI = "" }},
		{name: "invalid authorization version", mutate: func(c *licenseClaims) { c.AuthorizationVersion = -1 }},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			claims := licenseClaims{
				LicenseID:  "lic_test",
				InstanceID: "inst_test",
				Scope:      "enterprise",
				Services:   []string{"turing"},
				Models:     []string{"turing_small"},
				ExpiresAt:  time.Now().Add(time.Hour).Unix(),
				JTI:        "tok_test",
			}
			tt.mutate(&claims)
			token := signTestLicenseToken(t, privateKey, claims)
			handler := LicenseAuth(config.LicenseAuthConfig{Enabled: true, PublicKey: publicPEM}, nil)(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				t.Fatal("handler should not be called")
			}))
			req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{"model":"turing_small"}`))
			req.Header.Set("Authorization", "Bearer "+token)
			rr := httptest.NewRecorder()

			handler.ServeHTTP(rr, req)

			if rr.Code != http.StatusUnauthorized {
				t.Fatalf("expected 401, got %d", rr.Code)
			}
		})
	}
}

func TestLicenseAuthFailsClosedWhenRuntimeStateRequiredWithoutStore(t *testing.T) {
	privateKey, publicPEM := testRSAKeyPair(t)
	token := signTestLicenseToken(t, privateKey, licenseClaims{
		LicenseID:  "lic_test",
		InstanceID: "inst_test",
		Scope:      "enterprise",
		Services:   []string{"turing"},
		Models:     []string{"turing_small"},
		ExpiresAt:  time.Now().Add(time.Hour).Unix(),
		JTI:        "tok_test",
	})

	handler := LicenseAuth(config.LicenseAuthConfig{
		Enabled:              true,
		PublicKey:            publicPEM,
		RuntimeStateRequired: true,
	}, nil)(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		t.Fatal("handler should not be called")
	}))

	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{"model":"turing_small"}`))
	req.Header.Set("Authorization", "Bearer "+token)
	rr := httptest.NewRecorder()

	handler.ServeHTTP(rr, req)

	if rr.Code != http.StatusServiceUnavailable {
		t.Fatalf("expected 503, got %d", rr.Code)
	}
}

func testRSAKeyPair(t *testing.T) (*rsa.PrivateKey, string) {
	t.Helper()
	privateKey, err := rsa.GenerateKey(rand.Reader, 2048)
	if err != nil {
		t.Fatal(err)
	}
	publicDER, err := x509.MarshalPKIXPublicKey(&privateKey.PublicKey)
	if err != nil {
		t.Fatal(err)
	}
	publicPEM := string(pem.EncodeToMemory(&pem.Block{Type: "PUBLIC KEY", Bytes: publicDER}))
	return privateKey, publicPEM
}

func signTestLicenseToken(t *testing.T, privateKey *rsa.PrivateKey, claims licenseClaims) string {
	t.Helper()
	now := time.Now().Unix()
	if claims.Type == "" {
		claims.Type = "futureagi-managed-service-token"
	}
	if claims.Issuer == "" {
		claims.Issuer = "https://licenses.futureagi.com"
	}
	if claims.Audience == "" {
		claims.Audience = "futureagi-agentcc-gateway"
	}
	if claims.IssuedAt == 0 {
		claims.IssuedAt = now
	}
	if claims.NotBefore == 0 {
		claims.NotBefore = now
	}
	if claims.AuthorizationVersion == 0 {
		claims.AuthorizationVersion = 1
	}
	headerBytes, _ := json.Marshal(jwtHeader{Algorithm: "RS256", KeyID: "default"})
	payloadBytes, _ := json.Marshal(claims)
	header := base64.RawURLEncoding.EncodeToString(headerBytes)
	payload := base64.RawURLEncoding.EncodeToString(payloadBytes)
	signed := []byte(header + "." + payload)
	digest := sha256.Sum256(signed)
	sig, err := rsa.SignPKCS1v15(rand.Reader, privateKey, crypto.SHA256, digest[:])
	if err != nil {
		t.Fatal(err)
	}
	return header + "." + payload + "." + base64.RawURLEncoding.EncodeToString(sig)
}

// Third-party decision models are never a managed service: no licence token
// reaches a decision route, whatever services and models it claims. The
// handler is never called, so no Future AGI-held key can be used.
func TestDecisionRoutesAreNotManaged(t *testing.T) {
	privateKey, publicPEM := testRSAKeyPair(t)
	token := signTestLicenseToken(t, privateKey, licenseClaims{
		LicenseID:  "lic_test",
		InstanceID: "inst_test",
		Scope:      "enterprise",
		Services:   []string{"turing", "jev", "typesafe", "decision"},
		Models:     []string{"jev-1.13.0", "typesafe/jev-1.13.0", "gpt-6-luna", "turing_small"},
		ExpiresAt:  time.Now().Add(time.Hour).Unix(),
		JTI:        "tok_test",
	})
	handler := LicenseAuth(config.LicenseAuthConfig{Enabled: true, PublicKey: publicPEM}, nil)(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		t.Errorf("%s %s reached the handler with a licence token", r.Method, r.URL.Path)
	}))

	for _, tt := range []struct{ method, path, body string }{
		{http.MethodPost, "/v1/systemone", `{"model":"jev-1.13.0","state":"s","questions":{"q":{"type":"noul"}}}`},
		{http.MethodPost, "/v1/systemone", `{"model":"typesafe/jev-1.13.0","state":"s","questions":{"q":{"type":"noul"}}}`},
		{http.MethodPost, "/v1/decisions", `{"model":"gpt-6-luna","input":"x","questions":[{"type":"predicate"}]}`},
		{http.MethodPost, "/v1/decisions", `{"model":"turing_small","state":"s","questions":{"q":{"type":"noul"}}}`},
		{http.MethodGet, "/v1/decisions/models", ""},
	} {
		req := httptest.NewRequest(tt.method, tt.path, strings.NewReader(tt.body))
		req.Header.Set("Authorization", "Bearer "+token)
		rr := httptest.NewRecorder()
		handler.ServeHTTP(rr, req)
		if rr.Code != http.StatusForbidden {
			t.Errorf("%s %s: status %d, want 403", tt.method, tt.path, rr.Code)
		}
	}
	for _, model := range []string{"jev-1.13.0", "jev-latest", "pplx-decider-v1.1-27b", "gpt-6-luna", "typesafe/jev-1.13.0"} {
		if service := serviceForModel(model); service != "" {
			t.Errorf("serviceForModel(%q) = %q; decision models have no managed service", model, service)
		}
	}
}

// The usage meter wraps the ResponseWriter, so it has to stay transparent to
// http.ResponseController: the timeout middleware runs inside it and sets the
// response write deadline through it.
func TestUsageMeterResponseWriter_CarriesTheWriteDeadline(t *testing.T) {
	inner := &deadlineRecorder{ResponseWriter: httptest.NewRecorder()}
	w := &usageMeterResponseWriter{ResponseWriter: inner}

	want := time.Now().Add(90 * time.Second)
	if err := http.NewResponseController(w).SetWriteDeadline(want); err != nil {
		t.Fatalf("SetWriteDeadline through the usage meter: %v", err)
	}
	if !inner.deadline.Equal(want) {
		t.Errorf("deadline = %v, want %v", inner.deadline, want)
	}
}

// The native Google API gets a license refusal in Google's error shape.
func TestLicenseAuthRefusesInGoogleShapeOnTheNativeGoogleAPI(t *testing.T) {
	_, publicPEM := testRSAKeyPair(t)
	handler := LicenseAuth(config.LicenseAuthConfig{Enabled: true, PublicKey: publicPEM}, nil)(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		t.Fatal("handler should not be called")
	}))
	req := httptest.NewRequest(http.MethodPost, "/v1beta/models/gemini-x:generateContent", strings.NewReader(`{}`))
	req.Header.Set("Authorization", "Bearer eyJhbGciOiJSUzI1NiJ9.e30.c2ln")
	rr := httptest.NewRecorder()
	handler.ServeHTTP(rr, req)
	if rr.Code != http.StatusUnauthorized || !strings.Contains(rr.Body.String(), `"status":"UNAUTHENTICATED"`) || rr.Header().Get("WWW-Authenticate") == "" {
		t.Fatalf("status %d, WWW-Authenticate %q, body %s; want Google's 401", rr.Code, rr.Header().Get("WWW-Authenticate"), rr.Body)
	}
}

// The model checked must be the one served. The chat handler reads only the
// exact key "model", so a key that differs from it in case is refused, whichever
// of the two comes first.
func TestLicenseAuthChecksTheModelTheHandlerReads(t *testing.T) {
	privateKey, publicPEM := testRSAKeyPair(t)
	token := signTestLicenseToken(t, privateKey, licenseClaims{
		LicenseID: "lic_test", InstanceID: "inst_test", Scope: "enterprise",
		Services: []string{"turing"}, Models: []string{"turing_small"},
		ExpiresAt: time.Now().Add(time.Hour).Unix(), JTI: "tok_test",
	})
	for body, want := range map[string]int{
		`{"model":"turing_small"}`:                         http.StatusNoContent,
		`{"model":"turing_small","user":"u"}`:              http.StatusNoContent,
		`{"mod\u0065l":"turing_small"}`:                    http.StatusNoContent,
		`{"model":"gpt-4o"}`:                               http.StatusForbidden,
		`{"model":"gpt-4o","MODEL":"turing_small"}`:        http.StatusForbidden,
		`{"MODEL":"turing_small","model":"gpt-4o"}`:        http.StatusForbidden,
		`{"Model":"turing_small"}`:                         http.StatusForbidden,
		`{"model":"turing_small","model":"gpt-4o"}`:        http.StatusForbidden,
		`{"model":"gpt-4o","mod\u0065l":"gpt-4o-mini"}`:    http.StatusForbidden,
		`{"model":"turing_small","M\u004fDEL":"whatever"}`: http.StatusForbidden,
	} {
		served := ""
		handler := LicenseAuth(config.LicenseAuthConfig{Enabled: true, PublicKey: publicPEM}, nil)(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			var req models.ChatCompletionRequest
			if err := json.NewDecoder(r.Body).Decode(&req); err != nil {
				t.Errorf("%s: the handler cannot read the body: %v", body, err)
			}
			served = req.Model
			w.WriteHeader(http.StatusNoContent)
		}))
		req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(body))
		req.Header.Set("Authorization", "Bearer "+token)
		rr := httptest.NewRecorder()
		handler.ServeHTTP(rr, req)
		if rr.Code != want {
			t.Errorf("%s: status = %d, want %d", body, rr.Code, want)
		}
		if served != "" && served != "turing_small" {
			t.Errorf("%s: the handler was given model %q, outside the token's scope", body, served)
		}
	}
}

func TestLicenseAuthPassesVerifiedBundleTUIPrincipalWithoutElevation(t *testing.T) {
	_, publicPEM := testRSAKeyPair(t)
	called := false
	handler := LicenseAuth(config.LicenseAuthConfig{Enabled: true, PublicKey: publicPEM}, nil)(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		called = true
		if IsLicenseAuthorized(r.Context()) || GetLicenseClaims(r.Context()) != nil {
			t.Error("BundleTUIPrincipal must not be elevated to license authorization")
		}
		w.WriteHeader(http.StatusOK)
	}))

	req := httptest.NewRequest(http.MethodPost, "/v1/tools/execute", strings.NewReader(`{"tool":"github__list_issues"}`))
	req.Header.Set("Authorization", "Bearer eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1In0.sig")
	tuiKey := &auth.APIKey{
		ID:       "tui_org-a:usr-1",
		Source:   "tui_jwt",
		Status:   "active",
		Metadata: map[string]string{"org_id": "org-a", "user_id": "usr-1", "bundle_auth_method": "tui_jwt"},
	}
	req = req.WithContext(auth.WithBundleTUIPrincipal(req.Context(), tuiKey))
	rr := httptest.NewRecorder()
	handler.ServeHTTP(rr, req)
	if !called || rr.Code != http.StatusOK {
		t.Fatalf("expected verified BundleTUIPrincipal to pass through LicenseAuth, called=%v status=%d body=%s", called, rr.Code, rr.Body.String())
	}
}
