package middleware

import (
	"context"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/plugins/ipacl"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// A caller sees one answer while a gateway starts, whichever half is not here.
func TestBothHalvesOfAStartAnswerAlike(t *testing.T) {
	store := tenant.NewStore()
	store.AwaitSettings("http://app.invalid", "")
	got := ipacl.New(config.IPACLConfig{}, store).CheckClient(net.ParseIP("198.51.100.9"), "org", nil, "")
	if want := ErrGatewayStarting(); got == nil || got.Status != http.StatusServiceUnavailable || got.Code != want.Code ||
		got.Type != want.Type || got.RetryAfterSec != want.RetryAfterSec {
		t.Fatalf("without the settings: %+v, without the keys: %+v", got, want)
	}
	if got := ipacl.New(config.IPACLConfig{}, store).CheckClient(net.ParseIP("198.51.100.9"), "", nil, ""); got != nil {
		t.Fatalf("a key without an organization waits: %+v", got)
	}
}

// Waiting does not help an organization whose saved settings cannot be used, so
// its callers read what does.
func TestUnusableSettingsSayWhatHelps(t *testing.T) {
	app := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		_, _ = w.Write([]byte(`{"status": true, "result": {}, "unbuilt_org_ids": ["org"]}`))
	}))
	defer app.Close()
	store := tenant.NewStore()
	store.AwaitSettings(app.URL, "")
	if err := tenant.SyncFromControlPlane(context.Background(), app.URL, "", store); err != nil {
		t.Fatal(err)
	}
	got := ipacl.New(config.IPACLConfig{}, store).CheckClient(net.ParseIP("198.51.100.9"), "org", nil, "")
	if got == nil || got.Status != http.StatusServiceUnavailable || !strings.Contains(got.Message, "administrator") || strings.Contains(got.Message, "retry") {
		t.Fatalf("unusable settings: %+v", got)
	}
}
