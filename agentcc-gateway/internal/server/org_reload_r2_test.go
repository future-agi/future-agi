package server

import (
	"fmt"
	"io"
	"net/http"
	"strings"
	"testing"
	"time"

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
	h := NewOrgConfigHandlers(store, testAdminBearerCheck("synthetic-admin"), nil)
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

// The bulk handler notifies every org the load removed, including one
// written while the load runs: the store reports the removed orgs from under
// the lock it swaps under, where a list read before the load would miss it.
// A writer adds orgs throughout each load; afterwards every written org the
// load removed must have been notified. The interleaving is not forced, so
// a list read before the load is caught only when a write lands between the
// read and the swap; the many rounds make that likely.
func TestOrgReloadBulkLoadNotifiesOrgsWrittenDuringTheLoad(t *testing.T) {
	store := tenant.NewStore()
	h := NewOrgConfigHandlers(store, testAdminBearerCheck("synthetic-admin"), nil)
	notified := map[string]bool{}
	h.SetOnConfigChange(func(orgID string) { notified[orgID] = true })
	for round := range 200 {
		stop := make(chan struct{})
		written := make(chan []string, 1)
		go func() {
			var ids []string
			for i := 0; ; i++ {
				select {
				case <-stop:
					written <- ids
					return
				default:
				}
				id := fmt.Sprintf("written-%d-%d", round, i)
				store.Set(id, &tenant.OrgConfig{})
				ids = append(ids, id)
			}
		}()
		w := r5SubmitOrgConfig(h, []byte(`{}`), true)
		close(stop)
		ids := <-written
		if w.Code != http.StatusOK {
			t.Fatalf("bulk load refused: %d %s", w.Code, w.Body.String())
		}
		for _, id := range ids {
			if store.Get(id) == nil && !notified[id] {
				t.Fatalf("round %d: the bulk load removed %s without notifying it", round, id)
			}
		}
	}
}

// End to end through the speech relay: a session that bound no checks relays
// frames, and once a newer published revision adds a check the session would
// bind, its next frame is refused (1008 guardrail_unavailable) and never
// reaches the vendor. Nothing but the relay's revision filter refuses it:
// the session has no guardrail filter of its own.
func TestOrgReloadSpeechRelayRefusesFramesAfterPolicyChange(t *testing.T) {
	f := newSpeechFixture(t, "cartesia", "pre", "other-org", "block", nil)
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

	f.orgs.Set("voice-org", &tenant.OrgConfig{Guardrails: &tenant.GuardrailConfig{Checks: map[string]*tenant.GuardrailCheck{
		"speech-test": {Enabled: true, Action: "block"},
	}}})
	f.plugin.InvalidateDynamicCache("voice-org")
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
// config (the new revision is not published yet) is refused with a
// retryable 503 before the vendor is dialled or the client upgraded, not
// after the dial on its first frame.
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
	if err == nil || resp.StatusCode != http.StatusServiceUnavailable || !strings.Contains(string(body), `"code":"guardrail_config_updating"`) {
		t.Fatalf("binding behind the config was not refused before the dial: status=%d body=%s err=%v", resp.StatusCode, body, err)
	}
	if resp.Header.Get("Retry-After") == "" || resp.Header.Get("x-should-retry") == "false" {
		t.Fatalf("refusal before the dial is not marked retryable: %v", resp.Header)
	}
	f.mu.Lock()
	defer f.mu.Unlock()
	if f.dials != 1 {
		t.Fatalf("provider dials=%d, want 1 (the first session only)", f.dials)
	}
}
