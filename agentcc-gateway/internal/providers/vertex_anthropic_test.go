package providers

import (
	"context"
	"crypto/rand"
	"crypto/rsa"
	"crypto/x509"
	"encoding/json"
	"encoding/pem"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/anthropic"
)

// writeFakeServiceAccount writes a throwaway service account so the config
// loads without real credentials; nothing here exchanges it for a token.
func writeFakeServiceAccount(t *testing.T) string {
	t.Helper()
	key, err := rsa.GenerateKey(rand.Reader, 2048)
	if err != nil {
		t.Fatal(err)
	}
	der, err := x509.MarshalPKCS8PrivateKey(key)
	if err != nil {
		t.Fatal(err)
	}
	sa, _ := json.Marshal(map[string]string{
		"client_email": "fixture@example.iam.gserviceaccount.com",
		"private_key":  string(pem.EncodeToMemory(&pem.Block{Type: "PRIVATE KEY", Bytes: der})),
	})
	path := filepath.Join(t.TempDir(), "sa.json")
	if err := os.WriteFile(path, sa, 0o600); err != nil {
		t.Fatal(err)
	}
	return path
}

// The provider block deployment#543 adds must load and resolve the model to a
// Claude-on-Vertex provider.
func TestVertexAnthropic_DeploymentConfigLoads(t *testing.T) {
	t.Setenv("GOOGLE_CLOUD_PROJECT", "fixture-project")
	t.Setenv("GOOGLE_APPLICATION_CREDENTIALS", writeFakeServiceAccount(t))
	path := filepath.Join(t.TempDir(), "config.yaml")
	yaml := `providers:
  vertex_anthropic:
    base_url: "https://aiplatform.googleapis.com/v1/projects/${GOOGLE_CLOUD_PROJECT}/locations/global"
    api_format: "vertex_anthropic"
    credentials_file: "${GOOGLE_APPLICATION_CREDENTIALS}"
    models:
      - vertex_ai/claude-haiku-5-5
`
	if err := os.WriteFile(path, []byte(yaml), 0o600); err != nil {
		t.Fatal(err)
	}
	cfg, err := config.Load(path)
	if err != nil {
		t.Fatal(err)
	}
	pc := cfg.Providers["vertex_anthropic"]
	if pc.BaseURL != "https://aiplatform.googleapis.com/v1/projects/fixture-project/locations/global" || pc.CredentialsFile != os.Getenv("GOOGLE_APPLICATION_CREDENTIALS") {
		t.Fatalf("provider config = base_url %q credentials_file %q", pc.BaseURL, pc.CredentialsFile)
	}
	registry, err := NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	p, err := registry.Resolve("vertex_ai/claude-haiku-5-5")
	if err != nil {
		t.Fatal(err)
	}
	if _, ok := p.(*anthropic.VertexProvider); !ok {
		t.Fatalf("resolved %T, want *anthropic.VertexProvider", p)
	}
	if _, ok := p.(AnthropicNativeProvider); ok {
		t.Fatal("vertex provider must not take the native /v1/messages pass-through")
	}
}

func TestVertexAnthropic_RegistryRoutesToRawPredict(t *testing.T) {
	var path string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			return // the registry's connectivity probe for a localhost upstream
		}
		path = r.URL.Path
		w.Write([]byte(`{"id":"m","type":"message","role":"assistant","content":[{"type":"text","text":"ok"}],"stop_reason":"end_turn","usage":{"input_tokens":1,"output_tokens":1}}`))
	}))
	defer srv.Close()
	registry, err := NewRegistry(&config.Config{Providers: map[string]config.ProviderConfig{
		"vertex_anthropic": {BaseURL: srv.URL + "/v1/projects/p/locations/global", APIFormat: APIFormatVertexAnthropic, Models: []string{"vertex_ai/claude-haiku-5-5"}},
	}})
	if err != nil {
		t.Fatal(err)
	}
	p, err := registry.Resolve("vertex_ai/claude-haiku-5-5")
	if err != nil {
		t.Fatal(err)
	}
	_, err = p.ChatCompletion(context.Background(), &models.ChatCompletionRequest{
		Model:    "vertex_ai/claude-haiku-5-5",
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}},
	})
	if err != nil {
		t.Fatal(err)
	}
	if want := "/v1/projects/p/locations/global/publishers/anthropic/models/claude-haiku-5-5:rawPredict"; path != want {
		t.Fatalf("path = %q, want %q", path, want)
	}
}
