package server

import (
	"strings"
	"testing"
)

// nativeErrorMessage cuts a raw upstream body to 500 bytes. A cut inside a
// URL's userinfo leaves no "@", so the body is redacted before it is cut.
func TestRedactFinal2NativeErrorMessageCutInsideUserinfo(t *testing.T) {
	secret := "SYNTHPWcut0901" + strings.Repeat("x", 40)
	for _, pad := range []int{470, 480, 490} {
		body := strings.Repeat("p", pad) + " https://svc:" + secret + "@provider.invalid/v1 refused"
		got := nativeErrorMessage([]byte(body))
		if strings.Contains(got, "SYNTHPW") {
			t.Errorf("pad %d: part of the password survived the cut: %q", pad, got[len(got)-60:])
		}
	}
	control := strings.Repeat("p", 600)
	if got := nativeErrorMessage([]byte(control)); got != control[:500]+"..." {
		t.Errorf("control: a body without a credential was not cut as before")
	}
}
