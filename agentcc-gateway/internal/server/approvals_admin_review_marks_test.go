package server

import (
	"strings"
	"testing"
)

// The console writes a nonspacing or enclosing combining mark as its \uXXXX
// escape (6 bytes), not as the 2 or 3 bytes it is sent as, so a value of
// marks the console lists as too large must not be approved on the admin
// route either.
func TestAdminRouteCountsCombiningMarksAsTheirEscapes(t *testing.T) {
	f := w5Gateway(t)
	session := f.session(t, reviewPath, "w5-owner")
	for _, value := range []string{
		// 400 combining acute accents (U+0301, nonspacing): 800 bytes as
		// sent, 2400 bytes as the console shows them.
		"e" + strings.Repeat("\u0301", 400),
		// 400 combining enclosing circles (U+20DD, enclosing): 1200 bytes
		// as sent, 2400 bytes as the console shows them.
		"1" + strings.Repeat("\u20dd", 400),
	} {
		id := f.reviewCall(t, session, map[string]any{"repo": value}, nil)
		hash, _ := f.reviewRecord(t, id)["args_hash"].(string)
		reviewRefused(t, f, id, f.reviewDecide(id, "approve", hash), "approval_args_too_large")
		reviewDenies(t, f, id)
	}

	// A few marks are well under the cap: the approve is recorded.
	id := f.reviewCall(t, session, map[string]any{"repo": "e\u0301"}, nil)
	hash, _ := f.reviewRecord(t, id)["args_hash"].(string)
	if w := f.reviewDecide(id, "approve", hash); w.Code != 200 {
		t.Fatalf("approve of a short value with a mark = %d %s", w.Code, w.Body.String())
	}
}
