package netguard

import (
	"context"
	"errors"
	"net"
	"testing"
)

// RefusedLiteral decides, without a lookup, exactly the hosts checkHost
// refuses without one: metadata names and IP addresses that are not
// Allowed. A name that needs a lookup is left to the request's own check.
func TestRefusedLiteralMatchesTheRequestCheck(t *testing.T) {
	// Any lookup fails the test: none of these hosts may need one here.
	lookups := 0
	saved := lookupIPAddr
	lookupIPAddr = func(context.Context, string) ([]net.IPAddr, error) {
		lookups++
		return nil, errors.New("synthetic: no lookups in this test")
	}
	t.Cleanup(func() { lookupIPAddr = saved })

	for _, tc := range []struct {
		host                  string
		refused, refusedOpted bool // allowPrivate false, true
	}{
		{"127.0.0.1", true, true},
		{"::1", true, true},
		{"169.254.169.254", true, true},
		{"fe80::1%eth0", true, true},
		{"0.0.0.0", true, true},
		{"10.0.0.5", true, false},
		{"192.168.1.9", true, false},
		{"fd12::1", true, false},
		{"::ffff:127.0.0.1", true, true},
		{"64:ff9b::7f00:1", true, true},
		{"metadata.google.internal", true, true},
		{"METADATA.GOOGLE.INTERNAL.", true, true},
		{"8.8.8.8", false, false},
		{"2001:4860:4860::8888", false, false},
	} {
		for _, allowPrivate := range []bool{false, true} {
			want := tc.refused
			if allowPrivate {
				want = tc.refusedOpted
			}
			if got := RefusedLiteral(tc.host, allowPrivate); got != want {
				t.Errorf("RefusedLiteral(%q, %v) = %v, want %v", tc.host, allowPrivate, got, want)
			}
			// The request check agrees, with no lookup either.
			if err := checkHost(context.Background(), tc.host, allowPrivate); (err != nil) != want {
				t.Errorf("checkHost(%q, %v) = %v, want refused=%v", tc.host, allowPrivate, err, want)
			}
		}
	}
	if lookups != 0 {
		t.Fatalf("%d lookups for literal hosts, want none", lookups)
	}

	// A name is not decided without a lookup.
	for _, name := range []string{"localhost", "synthetic-host.example.test"} {
		if RefusedLiteral(name, false) {
			t.Errorf("RefusedLiteral(%q) = true, want it left to the request's check", name)
		}
	}
}
