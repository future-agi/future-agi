package main

import (
	"slices"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/capability"
	"github.com/futureagi/agentcc-gateway/internal/config"
)

// RED: the production wiring drops the replaced managed key when the overlap
// ends: after a reload both keys are held, then only the new one.
func TestManagedKeyRotationDropsTheOldKeyWhenTheOverlapEnds(t *testing.T) {
	old := map[string]config.ProviderConfig{"echo-a": {Managed: true, APIKey: "fagi-old-key", BaseURL: "https://echo-a.example.com"}}
	creds := capability.NewRotatingCredentials(old)
	next := &config.Config{Providers: map[string]config.ProviderConfig{"echo-a": {Managed: true, APIKey: "fagi-new-key", BaseURL: "https://echo-a.example.com"}}}

	rotateManagedKeys(creds, next, 20*time.Millisecond)
	if got := creds.HeldKeys("echo-a"); !slices.Equal(got, []string{"fagi-new-key", "fagi-old-key"}) {
		t.Fatalf("during the overlap held keys = %v, want new then old", got)
	}
	deadline := time.Now().Add(5 * time.Second)
	for time.Now().Before(deadline) {
		if got := creds.HeldKeys("echo-a"); slices.Equal(got, []string{"fagi-new-key"}) {
			return
		}
		time.Sleep(10 * time.Millisecond)
	}
	t.Fatalf("the old key is still held after the overlap: %v", creds.HeldKeys("echo-a"))
}
