package server

import (
	"io"
	"net/http"
	"strings"
	"testing"

	"github.com/gorilla/websocket"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/realtime"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// The bulk handler notifies the orgs it loaded and the orgs the store reports
// it removed, each once.
func TestOrgReloadBulkLoadNotifiesRemovedOrgs(t *testing.T) {
	store := tenant.NewStore()
	store.Set("synthetic-org", &tenant.OrgConfig{})
	store.Set("dropped-org", &tenant.OrgConfig{})
	h := NewOrgConfigHandlers(store, "synthetic-admin", nil)
	notified := map[string]int{}
	h.SetOnConfigChange(func(orgID string) { notified[orgID]++ })
	if w := r5SubmitOrgConfig(h, []byte(`{}`), true); w.Code != http.StatusOK {
		t.Fatalf("bulk load refused: %d %s", w.Code, w.Body.String())
	}
	if len(notified) != 2 || notified["synthetic-org"] != 1 || notified["dropped-org"] != 1 {
		t.Fatalf("notified %v, want synthetic-org and dropped-org once each", notified)
	}
	if store.Get("dropped-org") != nil {
		t.Fatal("bulk load kept the dropped org")
	}
}

// A speech session's relay filters pass frames through while its bound
// guardrail revision is current, and refuse the next frame once the org's
// guardrail config changes, also in a direction it bound no checks for,
// without running the inner filter.
func TestOrgReloadSpeechFiltersRefuseAfterPolicyChange(t *testing.T) {
	store := tenant.NewStore()
	store.Set("org-speech", &tenant.OrgConfig{})
	plugin := guardrails.NewPlugin(nil, nil, nil, nil, store)
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Metadata["org_id"] = "org-speech"
	policy, apiErr := plugin.BindRealtime(rc, guardrails.RealtimeTextBoth)
	if apiErr != nil {
		t.Fatalf("bind: %v", apiErr)
	}

	inner := 0
	filters := []func(int, []byte) ([]realtime.Frame, error){
		refuseAfterPolicyChange(policy, nil),
		refuseAfterPolicyChange(policy, func(kind int, data []byte) ([]realtime.Frame, error) {
			inner++
			return []realtime.Frame{{MessageType: kind, Data: data}}, nil
		}),
	}
	for _, filter := range filters {
		frames, err := filter(websocket.BinaryMessage, []byte{0, 1})
		if err != nil || len(frames) != 1 || frames[0].MessageType != websocket.BinaryMessage || string(frames[0].Data) != "\x00\x01" {
			t.Fatalf("current binding did not pass the frame: frames=%v err=%v", frames, err)
		}
	}

	store.Set("org-speech", &tenant.OrgConfig{Guardrails: &tenant.GuardrailConfig{Checks: map[string]*tenant.GuardrailCheck{
		"keyword-blocklist": {Enabled: true, Action: "block"},
	}}})
	plugin.InvalidateDynamicCache("org-speech")
	for _, filter := range filters {
		if frames, err := filter(websocket.BinaryMessage, []byte{0, 1}); err == nil || err.Error() != "guardrail_unavailable" || len(frames) != 0 {
			t.Fatalf("outdated binding relayed a frame: frames=%v err=%v", frames, err)
		}
	}
	if inner != 1 {
		t.Fatalf("inner filter ran %d times, want 1 (before the change only)", inner)
	}
}

// A speech session whose binding is already behind the org's guardrail
// config (the new revision is not published yet) is refused with 503 before
// the vendor is dialled, not after the dial on its first frame.
func TestOrgReloadSpeechBindBehindTheConfigIsRefusedBeforeTheDial(t *testing.T) {
	f := newSpeechFixture(t, "cartesia", "pre", "managed", "block", nil)
	client, _, err := f.dial(t, "/cartesia/tts/websocket", nil)
	if err != nil {
		t.Fatalf("first session: %v", err)
	}
	_ = client.Close()

	// The guardrail change reaches the store without the change callback,
	// so the published revision stays behind it.
	f.orgs.Set("voice-org", &tenant.OrgConfig{Guardrails: &tenant.GuardrailConfig{Checks: map[string]*tenant.GuardrailCheck{
		"speech-test": {Enabled: true, Action: "warn"},
	}}})
	client, resp, err := f.dial(t, "/cartesia/tts/websocket", nil)
	if client != nil {
		_ = client.Close()
	}
	if resp == nil {
		t.Fatalf("no refusal response: %v", err)
	}
	defer func() { _ = resp.Body.Close() }()
	body, readErr := io.ReadAll(resp.Body)
	if readErr != nil {
		t.Fatal(readErr)
	}
	if err == nil || resp.StatusCode != http.StatusServiceUnavailable || !strings.Contains(string(body), `"code":"guardrail_unavailable"`) {
		t.Fatalf("binding behind the config was not refused before the dial: status=%d body=%s err=%v", resp.StatusCode, body, err)
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.dials != 1 {
		t.Fatalf("provider dials=%d, want 1 (the first session only)", f.dials)
	}
}
