package recognize

import "testing"

// Phone detection is a documented no-op until a phone-number library is
// approved. This test pins that state so that replacing the hook is a visible
// change.
func TestPhoneHookIsNoOp(t *testing.T) {
	for _, text := range []string{"212-555-0123", "+44 20 7946 0958", "(212) 555-0123"} {
		if got := phoneFindings(text); got != nil {
			t.Errorf("phoneFindings(%q) = %v, want nil", text, got)
		}
	}
}
