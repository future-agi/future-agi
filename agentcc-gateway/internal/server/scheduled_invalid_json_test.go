package server

import (
	"net/http"
	"strings"
	"testing"
)

// A scheduled submit whose JSON does not fit the request names the field and
// the expected type as the caller knows them, never the gateway's Go types.
func TestScheduledSubmitInvalidJSONNamesNoGoType(t *testing.T) {
	srv := newMediaScopeServer(t, true)
	w := mediaCall(t, srv, "POST", "/v1/scheduled", mediaKeyA, `{"delay":7,"request":{}}`)
	if w.Code != http.StatusBadRequest || errorCode(t, w) != "invalid_json" {
		t.Fatalf("status %d body %s, want 400 invalid_json", w.Code, w.Body.String())
	}
	for _, internal := range []string{"Go struct", "scheduledSubmitRequest", "Go value"} {
		if strings.Contains(w.Body.String(), internal) {
			t.Errorf("answer names the gateway's own type (%q): %s", internal, w.Body.String())
		}
	}
}
