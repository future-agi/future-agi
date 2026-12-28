package openai

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/billing/inclusive"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestGenerationCostAsksWithTheKeyThatMadeTheCall(t *testing.T) {
	var asked []string
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		asked = append(asked, r.Method+" "+r.URL.String()+" "+r.Header.Get("Authorization"))
		fmt.Fprint(w, `{"data":{"id":"gen-1","model":"m","total_cost":0.0012}}`)
	}))
	defer srv.Close()
	p, err := New("openrouter", config.ProviderConfig{Type: "openrouter", BaseURL: srv.URL + "/api", APIKey: "key-a", Managed: true})
	if err != nil {
		t.Fatal(err)
	}
	lookup := models.CostLookup{GenerationID: "gen-1", Credential: models.CredentialFingerprint("key-a")}
	if micros, err := p.GenerationCost(context.Background(), lookup); err != nil || micros != 1200 {
		t.Fatalf("%d micros, %v; want 1200", micros, err)
	}
	for _, other := range []string{"", models.CredentialFingerprint("key-b")} {
		lookup.Credential = other
		if _, err := p.GenerationCost(context.Background(), lookup); err == nil || errors.Is(err, inclusive.ErrNoCost) {
			t.Errorf("credential %q: %v, want an error that means not yet", other, err)
		}
	}
	if len(asked) != 1 || asked[0] != "GET /api/v1/generation?id=gen-1 Bearer key-a" {
		t.Errorf("asked %q, want once with the key that made the call", asked)
	}
}
