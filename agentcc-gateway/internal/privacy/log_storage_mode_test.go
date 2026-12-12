package privacy

import (
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// OME-1480 / OME-1805: GatewayLogStorageMode="off" resolves ContentModeNone
// and marks Privacy.LogStorageDisabled() true.
func TestResolveContentModeWithGatewayLogStorageModeOff(t *testing.T) {
	got := ResolveContentMode(ContentModeSources{
		Org:                   "full",
		Default:               "full",
		GatewayLogStorageMode: "off",
	})
	if got.ContentMode != models.ContentModeNone {
		t.Fatalf("ContentMode = %q, want none", got.ContentMode)
	}
	if !got.LogStorageDisabled() {
		t.Fatalf("LogStorageDisabled() = false, want true")
	}
	if got.GatewayLogStorageMode != models.LogStorageModeOff {
		t.Fatalf("GatewayLogStorageMode = %q, want off", got.GatewayLogStorageMode)
	}

	gotOn := ResolveContentMode(ContentModeSources{
		Org:                   "full",
		Default:               "full",
		GatewayLogStorageMode: "raw_050",
	})
	if gotOn.ContentMode != models.ContentModeFull || gotOn.LogStorageDisabled() {
		t.Fatalf("raw_050 resolved = %+v, want full and enabled", gotOn)
	}
}
