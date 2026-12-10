package logging

import (
	"context"
	"encoding/json"
	"net/http"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func TestLogStorageModeOffSkipsEmitAndWebhookEvenWhenContentModeFull(t *testing.T) {
	store := tenant.NewStore()
	store.Set("org-zdr", &tenant.OrgConfig{
		Privacy: &tenant.PrivacyConfig{
			ContentMode:           "full",
			GatewayLogStorageMode: "off",
		},
	})
	store.Set("org-raw", &tenant.OrgConfig{
		Privacy: &tenant.PrivacyConfig{
			ContentMode:           "full",
			GatewayLogStorageMode: "raw_050",
		},
	})

	wh := newFakeLogWebhook(t, func(int, *http.Request) int { return http.StatusOK })
	defer wh.Close()

	cfg := enabledCfg()
	cfg.IncludeBodies = true
	p := New(cfg, store)
	flusher := NewLogFlusher(wh.URL, "", 50*time.Millisecond, 1)
	p.SetFlusher(flusher)

	// ZDR OFF org: even with ContentMode == "full" and bodies present, zero records are emitted or shipped.
	rcOff := newRC()
	rcOff.RequestID = "req-zdr-off"
	rcOff.Metadata[tenant.MetadataKeyOrgID] = "org-zdr"
	rcOff.Privacy.ContentMode = models.ContentModeFull
	rcOff.Request = &models.ChatCompletionRequest{
		Model:    "gpt-6.2-sol",
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"sensitive prompt"`)}},
	}
	p.ProcessResponse(context.Background(), rcOff)

	// Paid storage ON org: request record IS shipped normally.
	rcOn := newRC()
	rcOn.RequestID = "req-raw-on"
	rcOn.Metadata[tenant.MetadataKeyOrgID] = "org-raw"
	rcOn.Privacy.ContentMode = models.ContentModeFull
	rcOn.Request = &models.ChatCompletionRequest{
		Model:    "gpt-6.2-sol",
		Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"logged prompt"`)}},
	}
	p.ProcessResponse(context.Background(), rcOn)

	flusher.Close(context.Background())

	delivered := wh.delivered()
	if len(delivered) != 1 || delivered[0] != "req-raw-on" {
		t.Fatalf("delivered = %v, want only [req-raw-on] (req-zdr-off must never ship)", delivered)
	}
}
