package server

import (
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/gorilla/websocket"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// realtimeDialRegisteredValue is registered by the test in this file and by
// no other test. It has no shape the credential patterns know, so only its
// registration removes it. Registration is process-wide and has no undo; the
// value appears in no other test's text.
const realtimeDialRegisteredValue = "rtdialregistered4d3c2b1a9f"

// realtimeDialStub is realtimeStub with a realtime URL of its own.
type realtimeDialStub struct {
	realtimeStub
	url string
}

func (s *realtimeDialStub) ID() string                         { return "rt-dial-stub" }
func (s *realtimeDialStub) RealtimeURL(string) (string, error) { return s.url, nil }

// A realtime session whose upstream URL quotes a registered value and cannot
// be dialled: the URL does not parse (a bad %-escape in its path), so the
// dial fails at once, with no network, and its error quotes the URL. The
// client's session is closed with code 4502 and a reason that names the
// failure and holds none of the value.
func TestRealtimeDialErrorCloseReasonOmitsRegisteredValue(t *testing.T) {
	models.AddConfigSecrets(realtimeDialRegisteredValue)
	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{Name: "rt-ops", Key: rtInternalKey, Owner: "ops", KeyType: "internal"}}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	// The close reason with the value in it still fits a control frame, so
	// the reason reaches the client whether or not the value is removed.
	stub := &realtimeDialStub{url: "ws://h/" + realtimeDialRegisteredValue + "%zz"}
	registry.RegisterProvider(stub.ID(), stub, []string{rtModel})
	tenants := tenant.NewStore()
	tenants.Set(rtOrg, &tenant.OrgConfig{})
	ks := auth.NewKeyStore(cfg.Auth)
	srv := New(cfg, "", registry, pipeline.NewEngine(), ks, nil, nil, nil, testModelDBPtr(), tenants, nil)
	releaseTestServer(t, srv)
	srv.ready.Store(true)
	gw := httptest.NewServer(srv.httpServer.Handler)
	t.Cleanup(gw.Close)

	header := http.Header{"Authorization": {"Bearer " + rtInternalKey}}
	conn, resp, err := websocket.DefaultDialer.Dial("ws"+strings.TrimPrefix(gw.URL, "http")+"/v1/realtime?model="+rtModel, header)
	if err != nil {
		status := 0
		if resp != nil {
			status = resp.StatusCode
		}
		t.Fatalf("the session did not open (status %d): %v", status, err)
	}
	defer conn.Close()
	_ = conn.SetReadDeadline(time.Now().Add(5 * time.Second))

	_, _, err = conn.ReadMessage()

	var closed *websocket.CloseError
	if !errors.As(err, &closed) {
		t.Fatalf("read = %v, want the session closed", err)
	}
	if closed.Code != 4502 || !strings.Contains(closed.Text, "Unable to connect to upstream provider") {
		t.Errorf("close = %d %q, want 4502 naming the failed connection", closed.Code, closed.Text)
	}
	if strings.Contains(closed.Text, realtimeDialRegisteredValue) {
		t.Errorf("the close reason holds the registered value: %q", closed.Text)
	}
}
