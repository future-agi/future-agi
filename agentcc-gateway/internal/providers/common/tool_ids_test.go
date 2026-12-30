package common

import "testing"

func TestSanitizeToolID(t *testing.T) {
	if got := SanitizeToolID("call_ok-1"); got != "call_ok-1" {
		t.Fatalf("safe id changed: %q", got)
	}
	a := SanitizeToolID("functions.get_weather:0")
	b := SanitizeToolID("functions.get_weather/0")
	if a == b || len(a) > 64 || len(b) > 64 {
		t.Fatalf("IDs are not bounded and injective: %q %q", a, b)
	}
	for _, id := range []string{a, b} {
		for _, c := range id {
			if !((c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') || c == '_' || c == '-') {
				t.Fatalf("unsafe character in %q", id)
			}
		}
	}
}
