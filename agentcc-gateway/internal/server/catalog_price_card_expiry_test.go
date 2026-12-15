package server

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/catalog/sources"
)

// GET /-/catalog reports every loaded price card's expiry so the console can
// warn 14 days before a card goes stale (OME-1518).
func TestCatalogReportsPriceCardExpiry(t *testing.T) {
	sources.ForgetPriceCards()
	t.Cleanup(sources.ForgetPriceCards)
	g := newManagedTestGateway(t, managedOptIn())
	now := g.srv.handlers.catalog.Now()

	cardAged := func(provider string, age time.Duration) *sources.PriceCard {
		t.Helper()
		body := `{"provider":"` + provider + `","upstream_slug":"acme","upstream_fee_bps":0,"as_of":"` +
			now.Add(-age).Format(time.DateOnly) + `","source_url":"https://example.com/prices",` +
			`"models":[{"id":"acme-1","prices":{"prompt":"0.000001","completion":"0.000002"}}]}`
		card, err := sources.ParsePriceCard([]byte(body))
		if err != nil {
			t.Fatal(err)
		}
		return card
	}
	// as_of+80d: 10 days left, inside the 14-day lead. as_of+91d: stale.
	sources.RecordPriceCard("near-card", cardAged("near-card", 80*24*time.Hour), now)
	sources.RecordPriceCard("old-card", cardAged("old-card", 91*24*time.Hour), now)
	sources.RecordPriceCard("fresh-card", cardAged("fresh-card", 24*time.Hour), now)

	req := httptest.NewRequest(http.MethodGet, "/-/catalog", nil)
	req.Header.Set("Authorization", "Bearer "+adminToken)
	w := httptest.NewRecorder()
	g.srv.httpServer.Handler.ServeHTTP(w, req)
	if w.Code != http.StatusOK {
		t.Fatalf("catalog status=%d body=%s", w.Code, w.Body)
	}
	data := decode(t, w)
	for _, key := range []string{"snapshot_id", "stale", "age_seconds", "providers", "models"} {
		if _, ok := data[key]; !ok {
			t.Fatalf("catalog lost existing field %q", key)
		}
	}
	raw, ok := data["price_card_expiry"].([]any)
	if !ok || len(raw) != 3 {
		t.Fatalf("price_card_expiry = %#v, want 3 cards", data["price_card_expiry"])
	}
	got := map[string]map[string]any{}
	for _, item := range raw {
		row := item.(map[string]any)
		for _, key := range []string{"provider", "as_of", "days_until_stale", "near_stale", "stale"} {
			if _, ok := row[key]; !ok {
				t.Fatalf("price_card_expiry row lacks %q: %v", key, row)
			}
		}
		got[row["provider"].(string)] = row
	}
	if r := got["near-card"]; r["near_stale"] != true || r["stale"] != false || !strings.Contains(r["warning_banner"].(string), "near-card") {
		t.Errorf("as_of+80d card = %v, want near_stale and not stale", r)
	}
	if r := got["old-card"]; r["near_stale"] != true || r["stale"] != true {
		t.Errorf("as_of+91d card = %v, want stale", r)
	}
	if r := got["fresh-card"]; r["near_stale"] != false || r["stale"] != false {
		t.Errorf("fresh card = %v, want no warning", r)
	}
}
