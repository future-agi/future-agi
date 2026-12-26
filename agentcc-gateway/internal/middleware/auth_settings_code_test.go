package middleware

import (
	"net"
	"net/http"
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
