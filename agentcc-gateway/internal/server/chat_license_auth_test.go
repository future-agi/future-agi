package server

import (
	"context"
	"crypto/rand"
	"crypto/rsa"
	"crypto/x509"
	"encoding/pem"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

func TestChatCompletionLicenseAuthModes(t *testing.T) {
	key, err := rsa.GenerateKey(rand.Reader, 2048)
	if err != nil {
		t.Fatal(err)
	}
	pub := pem.EncodeToMemory(&pem.Block{Type: "RSA PUBLIC KEY", Bytes: x509.MarshalPKCS1PublicKey(&key.PublicKey)})
	license := signLicenceToken(t, key, []string{"turing"}, []string{"turing_small"})
	upstream := startMockOpenAI(t)
	defer upstream.Close()
	const chat = `{"model":"turing_small","messages":[{"role":"user","content":"hello"}]}`
	for _, tc := range []struct {
		name    string
		keyAuth bool
		bearer  string
		body    string
		want    int
	}{
		{"license only refuses key before body validation", false, routeTestKey, `{}`, http.StatusUnauthorized},
		{"license only accepts scoped license", false, license, chat, http.StatusOK},
		{"key auth accepts configured key", true, routeTestKey, chat, http.StatusOK},
	} {
		t.Run(tc.name, func(t *testing.T) {
			cfg := config.DefaultConfig()
			cfg.Auth.Enabled = tc.keyAuth
			cfg.Auth.Keys = []config.AuthKeyConfig{{Name: "test", Key: routeTestKey, KeyType: "internal"}}
			cfg.LicenseAuth = config.LicenseAuthConfig{Enabled: true, PublicKey: string(pub)}
			cfg.Providers = map[string]config.ProviderConfig{"openai": {APIFormat: "openai", BaseURL: upstream.URL, Models: []string{"turing_small"}}}
			registry, err := providers.NewRegistry(cfg)
			if err != nil {
				t.Fatal(err)
			}
			srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
			defer srv.Shutdown(context.Background())
			req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(tc.body))
			req.Header.Set("Authorization", "Bearer "+tc.bearer)
			res := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(res, req)
			if res.Code != tc.want {
				t.Fatalf("status = %d, want %d: %s", res.Code, tc.want, res.Body.String())
			}
		})
	}
}
