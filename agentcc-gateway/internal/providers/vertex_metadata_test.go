package providers

import (
	"context"
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/providers/gemini"
)

func TestKeylessVertexStartsWithUnusableAmbientFile(t *testing.T) {
	for _, tc := range []struct{ name, contents string }{
		{"empty", ""},
		{"invalid JSON", "not JSON"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			path := filepath.Join(t.TempDir(), "credentials.json")
			if err := os.WriteFile(path, []byte(tc.contents), 0o600); err != nil {
				t.Fatal(err)
			}
			t.Setenv("GOOGLE_APPLICATION_CREDENTIALS", path)
			_, err := NewRegistry(&config.Config{Providers: map[string]config.ProviderConfig{
				"vertex": {APIFormat: "gemini", BaseURL: "https://us-central1-aiplatform.googleapis.com", Models: []string{"fixture"}},
			}})
			if err != nil {
				t.Fatalf("unusable ambient file prevented gateway startup: %v", err)
			}
		})
	}
}

func TestVertexRegistryMetadataSelection(t *testing.T) {
	t.Setenv("GOOGLE_APPLICATION_CREDENTIALS", "")
	var hits atomic.Int32
	metadata := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits.Add(1)
		_, _ = fmt.Fprint(w, `{"access_token":"fixture","expires_in":3600}`)
	}))
	defer metadata.Close()
	t.Setenv("GCE_METADATA_HOST", metadata.Listener.Addr().String())
	for _, tc := range []struct {
		label, base, key string
		want             int32
	}{
		{"regional Vertex", "https://us-central1-aiplatform.googleapis.com", "", 1},
		{"explicit bearer", "https://aiplatform.googleapis.com", "fixture-key", 0},
		{"custom endpoint", "https://aiplatform.googleapis.com.example.invalid", "", 0},
		{"multi-region Vertex", "https://aiplatform.eu.rep.googleapis.com/v1beta1/projects/p/locations/eu", "", 1},
		{"multi-region look-alike", "https://aiplatform.eu.rep.googleapis.com.example.invalid", "", 0},
	} {
		t.Run(tc.label, func(t *testing.T) {
			cfg := config.ProviderConfig{APIFormat: "gemini", BaseURL: tc.base, APIKey: tc.key, Models: []string{"fixture"}, DialContext: func(context.Context, string, string) (net.Conn, error) {
				return nil, errors.New("fixture does not dial upstream")
			}}
			registry, err := NewRegistry(&config.Config{Providers: map[string]config.ProviderConfig{"fixture": cfg}})
			if err != nil {
				t.Fatal(err)
			}
			provider, ok := registry.GetProvider("fixture")
			if !ok {
				t.Fatal("missing provider")
			}
			before := hits.Load()
			_, _, _, _ = provider.(*gemini.Provider).GenerateContent(context.Background(), "fixture", []byte(`{}`), nil)
			if got := hits.Load() - before; got != tc.want {
				t.Errorf("metadata exchanges %d, want %d", got, tc.want)
			}
			orgCfg := resolveOrgConfig(operatorProviderConfig(cfg), "", nil)
			if orgCfg.AllowAmbientGoogleAuth {
				t.Fatal("org config retained ambient Google auth from operator config")
			}
			org, err := createProvider("fixture", orgCfg)
			if err != nil {
				t.Fatal(err)
			}
			before = hits.Load()
			_, _, _, _ = org.(*gemini.Provider).GenerateContent(context.Background(), "fixture", []byte(`{}`), nil)
			if hits.Load() != before {
				t.Fatal("org provider used operator identity")
			}
		})
	}
}
