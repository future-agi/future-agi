package meter

import (
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestErrorMessageForModeDropsFreeTextOutsideFullMode(t *testing.T) {
	upstreamErr := `validation failed: argument email="secret-customer@corp.example" rejected`
	if got := ErrorMessageForMode(models.ContentModeMetadata, upstreamErr, nil); got != "" {
		t.Fatalf("metadata mode kept upstream error text: %q", got)
	}
	if got := ErrorMessageForMode(models.ContentModeNone, upstreamErr, nil); got != "" {
		t.Fatalf("none mode kept upstream error text: %q", got)
	}
	if got := ErrorMessageForMode(models.ContentMode("unknown"), upstreamErr, nil); got != "" {
		t.Fatalf("unknown mode kept upstream error text: %q", got)
	}
	gotFull := ErrorMessageForMode(models.ContentModeFull, upstreamErr, nil)
	if !strings.Contains(gotFull, "validation failed") {
		t.Fatalf("full mode dropped error text: %q", gotFull)
	}
}
