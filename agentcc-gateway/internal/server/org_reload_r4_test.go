package server

import (
	"testing"
	"time"

	"github.com/gorilla/websocket"

	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// With no guardrail plugin in the pipeline (guardrails disabled in the
// gateway config), the relay binds each session with a stand-in plugin that
// receives no config changes. An open session still ends on its next frame
// once the store's config adds a check the session would bind, and that frame
// never reaches the vendor.
func TestOrgReloadSpeechStandInSessionEndsOnConfigChange(t *testing.T) {
	f := newSpeechFixture(t, "cartesia", "pre", "unavailable", "block", nil)
	// The org has a config, with no checks, when the session binds.
	f.orgs.Set("voice-org", &tenant.OrgConfig{})
	client, _, err := f.dial(t, "/cartesia/tts/websocket", nil)
	if err != nil {
		t.Fatal(err)
	}
	defer func() { _ = client.Close() }()
	first := `{"model_id":"sonic-3","transcript":"hello"}`
	if err := client.WriteMessage(websocket.TextMessage, []byte(first)); err != nil {
		t.Fatal(err)
	}
	if err := client.SetReadDeadline(time.Now().Add(3 * time.Second)); err != nil {
		t.Fatal(err)
	}
	if _, data, err := client.ReadMessage(); err != nil || string(data) != `{"type":"ack"}` {
		t.Fatalf("current session not relayed: %s %v", data, err)
	}

	// No change callback: nothing but the store knows about the change.
	f.orgs.Set("voice-org", &tenant.OrgConfig{Guardrails: &tenant.GuardrailConfig{Checks: map[string]*tenant.GuardrailCheck{
		"speech-test": {Enabled: true, Action: "block"},
	}}})
	if err := client.WriteMessage(websocket.TextMessage, []byte(`{"model_id":"sonic-3","transcript":"later"}`)); err != nil {
		t.Fatal(err)
	}
	requireSpeechClose(t, client, "guardrail_unavailable")
	f.mu.Lock()
	defer f.mu.Unlock()
	if len(f.received) != 1 || f.received[0] != first {
		t.Fatalf("vendor received %v, want only the frame before the change", f.received)
	}
}
