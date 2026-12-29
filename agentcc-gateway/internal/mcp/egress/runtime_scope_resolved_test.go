package egress

import (
	"errors"
	"strings"
	"sync/atomic"
	"testing"
	"time"
)

// The runtime is opened by the name dialled and decided again on each address
// that name resolves to: a runtime name that resolves to a forbidden or
// metadata address, or to an address the listing does not cover, is refused
// at dial time whatever the runtime entry says.
func TestOME29Fix4_RuntimeNameResolvingToForbiddenIsRefused(t *testing.T) {
	g, err := NewRuntimeGuard(fix4PlainDialer(t), "connectors.internal:8790")
	if err != nil {
		t.Fatal(err)
	}
	scoped := &Dialer{allow: allowList{runtimeEntry(g.Addr())}}
	for _, resolved := range []string{"169.254.169.254:8790", "[fd00:ec2::254]:8790", "0.0.0.0:8790", "100.100.100.200:8790"} {
		var refused *RefusedError
		if err := scoped.check("connectors.internal", resolved, true); !errors.As(err, &refused) || refused.Reason != ReasonForbidden {
			t.Errorf("runtime name resolving to %s: %v, want a forbidden refusal", resolved, err)
		}
	}
	// The runtime's private address is open for the runtime's name and port
	// only: another name or port resolving there is not the runtime.
	if err := scoped.check("connectors.internal", "10.0.0.5:8790", true); err != nil {
		t.Errorf("the runtime itself: %v", err)
	}
	for _, c := range []struct{ host, resolved string }{
		{"other.internal", "10.0.0.5:8790"},
		{"10.0.0.5", "10.0.0.5:8790"},
		{"connectors.internal", "10.0.0.5:8791"},
	} {
		if err := scoped.check(c.host, c.resolved, true); err == nil {
			t.Errorf("%s at %s was let through as the runtime", c.host, c.resolved)
		}
	}
}

func fix4PlainDialer(t *testing.T) *Dialer {
	t.Helper()
	d, err := New(Options{})
	if err != nil {
		t.Fatal(err)
	}
	return d
}

// The runtime client refuses, before any connection, a request that names the
// runtime by a zero-padded port or with an empty query unless it is exactly
// the endpoint it was built for: the dialer reads "0<port>" as the runtime's
// port, so the endpoint check must too.
func TestOME29Fix4_RuntimeClientRefusesAnotherSpellingOfThePort(t *testing.T) {
	var hits atomic.Int32
	rt := counted(t, &hits)
	d := runtimeDialer(t, hostPort(t, rt))
	host, port, _ := strings.Cut(hostPort(t, rt), ":")
	c := d.RuntimeClient(5*time.Second, rt.URL+"/gmail/mcp")
	for _, u := range []string{
		"http://" + host + ":0" + port + "/slack/mcp",
		"http://" + host + ":000" + port + "/gmail/other",
		"http://" + host + ":0" + port + "/gmail/mcp?x=1",
		rt.URL + "/gmail/mcp?",
	} {
		_, err := c.Get(u)
		wantRefused(t, err)
	}
	if hits.Load() != 0 {
		t.Fatalf("the runtime was reached %d times", hits.Load())
	}
}
