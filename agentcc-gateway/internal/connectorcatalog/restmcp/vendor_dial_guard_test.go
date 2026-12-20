package restmcp

import (
	"errors"
	"net/http"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/mcp/egress"
)

// TestVendorClientRefusesEveryUnsafeAddressClass: the vendor client refuses,
// at connect time and before any byte is sent, each class of address a vendor
// call must never reach: loopback, private, link-local, unique-local,
// unspecified, multicast and the cloud metadata addresses, IPv4 and IPv6,
// including IPv4-mapped IPv6 spellings.
func TestVendorClientRefusesEveryUnsafeAddressClass(t *testing.T) {
	srv, err := New(nil, Options{})
	if err != nil {
		t.Fatal(err)
	}
	for target, want := range map[string]egress.Reason{
		"https://127.0.0.1:9/":                     egress.ReasonNotAllowed,
		"https://[::1]:9/":                         egress.ReasonNotAllowed,
		"https://10.0.0.1/":                        egress.ReasonNotAllowed,
		"https://172.16.0.1/":                      egress.ReasonNotAllowed,
		"https://192.168.0.1/":                     egress.ReasonNotAllowed,
		"https://[fc00::1]/":                       egress.ReasonNotAllowed,
		"https://[::ffff:10.0.0.1]/":               egress.ReasonNotAllowed,
		"https://[::ffff:127.0.0.1]:9/":            egress.ReasonNotAllowed,
		"https://169.254.1.1/":                     egress.ReasonForbidden,
		"https://169.254.169.254/":                 egress.ReasonForbidden,
		"https://[fe80::1]/":                       egress.ReasonForbidden,
		"https://[fd00:ec2::254]/":                 egress.ReasonForbidden,
		"https://[::ffff:169.254.169.254]/":        egress.ReasonForbidden,
		"https://0.0.0.0/":                         egress.ReasonForbidden,
		"https://[::]/":                            egress.ReasonForbidden,
		"https://224.0.0.1/":                       egress.ReasonForbidden,
		"https://[ff02::1]/":                       egress.ReasonForbidden,
		"http://100.100.100.200/latest/meta-data/": egress.ReasonForbidden,
	} {
		resp, err := srv.vendor.http.Get(target)
		if resp != nil {
			resp.Body.Close()
		}
		var refused *egress.RefusedError
		if !errors.As(err, &refused) {
			t.Errorf("GET %s: %v, want an egress refusal", target, err)
			continue
		}
		if refused.Reason != want {
			t.Errorf("GET %s: refused as %s, want %s", target, refused.Reason, want)
		}
	}
}

// TestVendorRedirectToMetadataIsNeverReached: a vendor (reachable here only
// because the operator replays it from loopback) that answers with a redirect
// to the metadata address gets no connection there: the runtime's client
// returns the 3xx unfollowed, and even a client that did follow it would be
// refused by the connect-time guard.
func TestVendorRedirectToMetadataIsNeverReached(t *testing.T) {
	fake := newVendorFake(t, func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Location", "http://169.254.169.254/latest/meta-data/")
		w.WriteHeader(http.StatusFound)
	})
	srv, err := New(nil, Options{Replay: map[string]string{gmailOrigin: fake.URL}})
	if err != nil {
		t.Fatal(err)
	}
	resp, err := srv.vendor.http.Get(fake.URL + "/start")
	if err != nil {
		t.Fatalf("the replayed vendor: %v", err)
	}
	resp.Body.Close()
	if resp.StatusCode != http.StatusFound {
		t.Errorf("status %d, want the 302 returned unfollowed", resp.StatusCode)
	}

	following := *srv.vendor.http
	following.CheckRedirect = nil
	resp, err = following.Get(fake.URL + "/start")
	if resp != nil {
		resp.Body.Close()
	}
	var refused *egress.RefusedError
	if !errors.As(err, &refused) || refused.Reason != egress.ReasonForbidden {
		t.Errorf("a following client: %v, want the metadata address refused as forbidden", err)
	}
}
