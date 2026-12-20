package privacy

import (
	"net/http"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func TestRequestContentModeRepeatedHeadersMostRestrictiveAnyOrder(t *testing.T) {
	cases := []struct {
		name   string
		values []string
		want   models.ContentMode
	}{
		{"full_then_none", []string{"full", "none"}, models.ContentModeNone},
		{"none_then_full", []string{"none", "full"}, models.ContentModeNone},
		{"full_then_metadata", []string{"full", "metadata"}, models.ContentModeMetadata},
		{"metadata_then_full", []string{"metadata", "full"}, models.ContentModeMetadata},
		{"metadata_then_none", []string{"metadata", "none"}, models.ContentModeNone},
		{"coalesced_fails_closed", []string{"full, none"}, models.ContentModeNone},
		{"unknown_second_fails_closed", []string{"full", "bogus"}, models.ContentModeNone},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			h := http.Header{}
			for _, v := range tc.values {
				h.Add(LogContentHeader, v)
			}
			raw := RequestContentMode(h)
			got := ResolveContentMode(ContentModeSources{Request: raw})
			if got.ContentMode != tc.want {
				t.Fatalf("values=%v -> RequestContentMode=%q resolved=%q, want %q", tc.values, raw, got.ContentMode, tc.want)
			}
		})
	}
}
