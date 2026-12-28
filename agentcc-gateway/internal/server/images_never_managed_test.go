package server

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Images are made only on an own provider: managedEndpoint admits only chat and
// /v1/messages. OpenRouter lists a price per token of an image, never the
// price of a whole one, so an image made on managed credit would have no price
// to hold or charge. Do not open the endpoint to managed models before it has one.
func TestImagesNeverManagedForTheyHaveNoPricePerImage(t *testing.T) {
	g := newManagedTestGateway(t, managedOptIn())
	g.ledger.SetMicros("org-m", auth.USDToMicros(5))
	catalog.Seed(g.srv.handlers.catalog, []catalog.Source{{ProviderID: "openrouter", Type: catalog.SourceOpenRouter}})
	const model = "google/gemini-3-pro-image"
	if card, ok := g.srv.handlers.catalog.PriceCard("openrouter", model, ""); !ok || !card.ImagePerToken {
		t.Fatalf("the listed card is %+v, want one with a price per token of an image", card)
	}
	for _, endpoint := range []string{"image", "images"} {
		if managedEndpoint(&models.RequestContext{EndpointType: endpoint}) {
			t.Errorf("managedEndpoint(%q) = true", endpoint)
		}
	}
	before := g.account(t, "org-m")
	for _, name := range []string{model, "openrouter/" + model} {
		req := httptest.NewRequest("POST", "/v1/images/generations", strings.NewReader(`{"model":"`+name+`","prompt":"a cat","n":10}`))
		req.Header.Set("Authorization", "Bearer "+managedOrgKey)
		req.Header.Set("Content-Type", "application/json")
		w := httptest.NewRecorder()
		g.srv.httpServer.Handler.ServeHTTP(w, req)
		t.Logf("%s: %d %s", name, w.Code, w.Body.String())
		if w.Code < http.StatusBadRequest || w.Header().Get("x-agentcc-provider") != "" {
			t.Errorf("%s: status %d from %q, want a refusal", name, w.Code, w.Header().Get("x-agentcc-provider"))
		}
	}
	if after := g.account(t, "org-m"); after != before {
		t.Errorf("the org's credit went from %+v to %+v", before, after)
	}
	if n := len(g.outbox("org-m")); n != 0 {
		t.Errorf("settlement records = %d, want 0", n)
	}
}
