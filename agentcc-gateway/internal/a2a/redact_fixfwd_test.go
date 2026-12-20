package a2a

import (
	"strings"
	"testing"
)

// Class (vi): an agent's error body longer than what is read, whose read
// ends inside a URL's userinfo. Redaction shrinks what comes before, so the
// URL's front falls inside what the error keeps; none of it may go out.
func TestRedactFixFwd_ReadErrorBodyCutInsideURL(t *testing.T) {
	head := "upstream refused https://u:" + strings.Repeat("P", errorBodyReadLimit-200) + "@h.invalid/v1 then "
	tail := "https://SYNTHA2ACUT01" + strings.Repeat("Q", 400) + "@h.invalid/v1"
	got := readErrorBody(strings.NewReader(head + tail))
	if strings.Contains(got, "SYNTH") {
		t.Errorf("the front of a cut credential went out: %q", got[max(0, len(got)-120):])
	}
	if !strings.HasPrefix(got, "upstream refused https://u:REDACTED@h.invalid/v1 then ") {
		t.Errorf("the text before the cut URL did not stay: %q", got[:min(len(got), 120)])
	}
	// A body read whole keeps its URLs as RedactCredentials leaves them.
	whole := "upstream refused https://h.invalid/v1?alt=media"
	if got := readErrorBody(strings.NewReader(whole)); got != whole {
		t.Errorf("a body read whole changed: %q", got)
	}
}
