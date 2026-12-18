package routing

import (
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/modeldb"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// An auto-routing price cap reads a scheduled model's price as of now: Gemini
// 3.7 Flash's input price is under a $1/M cap until 2027 and over it from
// 00:00 UTC on 1 Jan 2027.
func TestAutoPriceCapReadsTheScheduledPriceAtNow(t *testing.T) {
	db := modeldb.New(modeldb.BundledModels, nil)
	req := &models.ChatCompletionRequest{Messages: []models.Message{userMsg("hello")}}
	for _, tc := range []struct {
		at     time.Time
		capped bool
	}{
		{time.Date(2026, 12, 31, 23, 59, 59, 0, time.UTC), false},
		{time.Date(2027, 1, 1, 0, 0, 0, 0, time.UTC), true},
	} {
		restore := modeldb.SetPricingClock(func() time.Time { return tc.at })
		info, ok := db.ForProvider("gemini", "gemini-3.7-flash")
		if !ok {
			restore()
			t.Fatal("no gemini-3.7-flash entry")
		}
		pool := append(autoPool(), AutoCandidate{Model: "gemini-3.7-flash", ProviderID: "gemini", Info: info})
		d, err := ChooseAuto(req, pool, AutoPolicy{MaxInputPerMTok: 1})
		restore()
		if err != nil {
			t.Fatal(err)
		}
		if got := rejected(d, "gemini-3.7-flash"); got != tc.capped {
			t.Errorf("at %v: rejected = %v, want %v (rejections %+v)", tc.at, got, tc.capped, d.Rejected)
		}
	}
}
