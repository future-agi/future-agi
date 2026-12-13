package streaming

import (
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// streamRegisteredValue is registered by the test in this file and by no
// other test. It has no shape the credential patterns know, so only its
// registration removes it. Registration is process-wide and has no undo; the
// value appears in no other test's text.
const streamRegisteredValue = "streamregisteredvalue6f5e4d3c2b"

// streamOwnKey stands for a request's or an adapter's own key: it is never
// registered and has no shape the credential patterns know.
const streamOwnKey = "zq-stream-own-key-1a2b3c4d5e6f"

// An error event the server relays (RedactErrorEvent) loses a registered
// value with no secrets given, and the given key as well when it is given;
// an adapter's error body (RedactProviderErrorEvent) loses the given key and
// keeps the registered value, for the server's own check to find. The rest
// of the text is kept either way.
func TestErrorEventRegisteredValueRemoval(t *testing.T) {
	models.AddConfigSecrets(streamRegisteredValue)
	raw := "event: error\ndata: " + `{"type":"error","error":{"message":"stream fixture text for ` + streamOwnKey + ` and ` + streamRegisteredValue + `"}}` + "\n\n"
	for _, tc := range []struct {
		name       string
		got        Event
		keyGone    bool
		valueGone  bool
		keyChecked bool
	}{
		{"relayed, no secrets", RedactErrorEvent(Event{Raw: []byte(raw), Name: "error"}), false, true, false},
		{"relayed, own key", RedactErrorEvent(Event{Raw: []byte(raw), Name: "error"}, streamOwnKey), true, true, true},
		{"adapter, own key", RedactProviderErrorEvent(Event{Raw: []byte(raw), Name: "error"}, streamOwnKey), true, false, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			out := string(tc.got.Raw)
			if gone := !strings.Contains(out, streamRegisteredValue); gone != tc.valueGone {
				t.Errorf("registered value removed = %v, want %v:\n%s", gone, tc.valueGone, out)
			}
			if gone := !strings.Contains(out, streamOwnKey); tc.keyChecked && gone != tc.keyGone {
				t.Errorf("own key removed = %v, want %v:\n%s", gone, tc.keyGone, out)
			}
			if !strings.Contains(out, "stream fixture text for ") {
				t.Errorf("the event lost the text around the values:\n%s", out)
			}
		})
	}
}
