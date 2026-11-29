package providers

import (
	"context"
	"errors"
	"fmt"
	"net"
	"net/http"
	"net/http/httptest"
	"sync/atomic"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/providers/gemini"
)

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
			_, _, _ = provider.(*gemini.Provider).GenerateContent(context.Background(), "fixture", []byte(`{}`), nil)
			if got := hits.Load() - before; got != tc.want {
				t.Errorf("metadata exchanges %d, want %d", got, tc.want)
			}
			org, err := createProvider("fixture", resolveOrgConfig(cfg, "", nil))
			if err != nil {
				t.Fatal(err)
			}
			before = hits.Load()
			_, _, _ = org.(*gemini.Provider).GenerateContent(context.Background(), "fixture", []byte(`{}`), nil)
			if hits.Load() != before {
				t.Fatal("org provider used operator identity")
			}
		})
	}
}
