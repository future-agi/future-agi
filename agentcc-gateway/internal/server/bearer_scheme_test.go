package server

import (
	"crypto/rand"
	"crypto/rsa"
	"crypto/x509"
	"encoding/pem"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

// Every layer that reads a credential accepts the same spellings of the Bearer
// scheme: the key gate, the handlers, the auth plugin,
// license auth and the admin routes on either listener.
func TestBearerSchemeInAnyCaseIsAcceptedByEveryLayer(t *testing.T) {
	key, err := rsa.GenerateKey(rand.Reader, 2048)
	if err != nil {
		t.Fatal(err)
	}
	pub := pem.EncodeToMemory(&pem.Block{Type: "RSA PUBLIC KEY", Bytes: x509.MarshalPKCS1PublicKey(&key.PublicKey)})
	license := signLicenceToken(t, key, []string{"turing"}, []string{"turing_small"})
	licensed := func(t *testing.T) http.Handler {
		upstream := startMockOpenAI(t)
		t.Cleanup(upstream.Close)
		cfg := config.DefaultConfig()
		cfg.LicenseAuth = config.LicenseAuthConfig{Enabled: true, PublicKey: string(pub)}
		cfg.Providers = map[string]config.ProviderConfig{"openai": {APIFormat: "openai", BaseURL: upstream.URL, Models: []string{"turing_small"}}}
		registry, err := providers.NewRegistry(cfg)
		if err != nil {
			t.Fatal(err)
		}
		srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
		releaseTestServer(t, srv)
		return srv.httpServer.Handler
	}
	keyed := func(t *testing.T) http.Handler {
		g := newManagedTestGatewayWith(t, managedOptIn(), managedGatewayOptions{authPlugin: true})
		g.ledger.SetMicros("org-m", auth.USDToMicros(10))
		return g.srv.httpServer.Handler
	}
	const adminToken = "synthetic-admin-bearer-token-0123456789"
	admin := func(listenAddr string) func(*testing.T) http.Handler {
		return func(t *testing.T) http.Handler {
			cfg := config.DefaultConfig()
			cfg.Admin.Token = adminToken
			cfg.Admin.ListenAddr = listenAddr
			registry, err := providers.NewRegistry(cfg)
			if err != nil {
				t.Fatal(err)
			}
			srv := New(cfg, "", registry, pipeline.NewEngine(), auth.NewKeyStore(cfg.Auth), nil, nil, nil, testModelDBPtr(), nil, nil)
			releaseTestServer(t, srv)
			return srv.AdminHandler()
		}
	}
	for _, tc := range []struct {
		name, method, path, body, credential string
		handler                              func(*testing.T) http.Handler
	}{
		{"models list handler", http.MethodGet, "/v1/models", "", managedOrgKey, keyed},
		{"chat through the auth plugin", http.MethodPost, "/v1/chat/completions", chatBody(identTestModel), managedOrgKey, keyed},
		{"license token", http.MethodPost, "/v1/chat/completions", `{"model":"turing_small","messages":[{"role":"user","content":"hello"}]}`, license, licensed},
		{"admin route", http.MethodGet, "/-/keys", "", adminToken, admin("")},
		{"admin route on its own listener", http.MethodGet, "/-/keys", "", adminToken, admin("127.0.0.1:0")},
	} {
		t.Run(tc.name, func(t *testing.T) {
			h := tc.handler(t)
			for _, sent := range []struct {
				scheme string
				want   int
			}{{"Bearer ", 200}, {"bearer ", 200}, {"BEARER ", 200}, {"Bearer\t", 401}, {"Basic ", 401}} {
				req := httptest.NewRequest(tc.method, tc.path, strings.NewReader(tc.body))
				req.Header.Set("Content-Type", "application/json")
				req.Header.Set("Authorization", sent.scheme+tc.credential)
				w := httptest.NewRecorder()
				h.ServeHTTP(w, req)
				if w.Code != sent.want {
					t.Errorf("%q: status %d, want %d: %s", sent.scheme, w.Code, sent.want, w.Body)
				}
			}
		})
	}
}

// The internal service gate stays strict: it reads the header as it was sent.
func TestInternalServiceStillRequiresTheExactBearerScheme(t *testing.T) {
	g, probe := identGateway(t, nil)
	r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(chatBody(identTestModel)))
	r.Header.Set("Idempotency-Key", nextInternalServiceTestKey())
	r.Header.Set("Authorization", "bearer "+identTestBearer)
	r.Header.Set("X-Org-Id", "org-named")
	r.Header.Set("X-Workspace-Id", "workspace-named")
	r.Header.Set("x-agentcc-billing-mode", "managed")
	r.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	g.srv.internalServer.Handler.ServeHTTP(w, r)
	if w.Code != http.StatusUnauthorized && w.Code != http.StatusForbidden {
		t.Fatalf("status %d, want a refusal: %s", w.Code, w.Body)
	}
	if probe.calls != 0 || g.managed.calls() != 0 {
		t.Fatal("a refused service request reached the pipeline or the provider")
	}
}
