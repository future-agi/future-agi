package server

import (
	"context"
	"crypto/hmac"
	"crypto/sha256"
	"encoding/hex"
	"net/http/httptest"
	"strconv"
	"strings"
	"testing"
	"time"

	ct "github.com/futureagi/agentcc-gateway/internal/connectortriggers"
)

// slackRouteControl has the fixture's endpoint belong to a Slack app.
type slackRouteControl struct{ *triggerRouteControl }

func (c slackRouteControl) ResolveEndpoint(ctx context.Context, id string) (ct.Endpoint, ct.Vendor, []byte, error) {
	ep, _, key, err := c.triggerRouteControl.ResolveEndpoint(ctx, id)
	ep.Event = "app_mention"
	return ep, ct.Vendor{Scheme: "hmac-sha256", Header: "X-Slack-Signature", Prefix: "v0=", Format: "slack-v0", Event: ep.Event, EventIDPointer: "/event_id", EventTypePointer: "/event/type"}, key, err
}

// Slack's question is answered only when it is signed and says it is JSON.
func TestSlackChallengeIsAnsweredOnlyToSignedJSON(t *testing.T) {
	srv, service, control, _ := triggerRouteFixture(t, true)
	srv.SetConnectorTriggers(service, slackRouteControl{control})
	const body = `{"type":"url_verification","challenge":"3eZbrw1aB"}`
	for name, tc := range map[string]struct {
		contentType, key string
		status           int
	}{
		"json":              {"application/json", "v", 200},
		"json with charset": {"application/json; charset=utf-8", "v", 200},
		"text":              {"text/plain", "v", 415},
		"missing":           {"", "v", 415},
		"unsigned json":     {"application/json", "x", 401},
		"unsigned text":     {"text/plain", "x", 401},
	} {
		t.Run(name, func(t *testing.T) {
			at := strconv.FormatInt(time.Now().Unix(), 10)
			mac := hmac.New(sha256.New, []byte(strings.Repeat(tc.key, 32)))
			_, _ = mac.Write([]byte("v0:" + at + ":" + body))
			r := httptest.NewRequest("POST", "/v1/connectors/triggers/"+triggerRouteEndpointID, strings.NewReader(body))
			r.Header.Set("X-Slack-Request-Timestamp", at)
			r.Header.Set("X-Slack-Signature", "v0="+hex.EncodeToString(mac.Sum(nil)))
			if tc.contentType != "" {
				r.Header.Set("Content-Type", tc.contentType)
			}
			w := httptest.NewRecorder()
			srv.httpServer.Handler.ServeHTTP(w, r)
			if w.Code != tc.status {
				t.Fatalf("answer = %d %s, want %d", w.Code, w.Body, tc.status)
			}
			if tc.status != 200 {
				if strings.Contains(w.Body.String(), "3eZbrw1aB") {
					t.Errorf("a refusal repeats the challenge: %s", w.Body)
				}
				return
			}
			if got := strings.TrimSpace(w.Body.String()); got != `{"challenge":"3eZbrw1aB"}` || w.Header().Get("Content-Type") != "application/json" || w.Header().Get("X-Content-Type-Options") != "nosniff" {
				t.Errorf("answer = %s, headers %v", got, w.Header())
			}
		})
	}
}
