package server

import (
	"net/http/httptest"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// x-agentcc-cost-source names a model database price "catalogue", the value
// the request's metadata and log carry; every other source is sent as it is,
// and a request with no source sends no header.
func TestCatalogueSourceLabelInResponseHeader(t *testing.T) {
	for _, tc := range []struct {
		name   string
		source models.CostSource
		want   string
	}{
		{"model database", models.CostSourceModelDB, "catalogue"},
		{"org custom", models.CostSourceOrgCustom, "org_custom"},
		{"provider reported", models.CostSourceProviderReported, "provider_reported"},
		{"unpriced", models.CostSourceUnpriced, "unpriced"},
		{"no source", "", ""},
	} {
		t.Run(tc.name, func(t *testing.T) {
			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.Billing.CostSource = tc.source
			w := httptest.NewRecorder()
			setChargeEvidenceHeaders(w, rc)
			if got := w.Header().Get("x-agentcc-cost-source"); got != tc.want {
				t.Fatalf("x-agentcc-cost-source = %q, want %q", got, tc.want)
			}
		})
	}
}
