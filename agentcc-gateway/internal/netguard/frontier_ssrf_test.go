package netguard

import (
	"context"
	"errors"
	"net"
	"net/http"
	"testing"
)

func TestDialContext_RefusesMetadataHostnamesBeforeDNS(t *testing.T) {
	dial := DialContext(net.Dialer{}, true) // even with allowPrivate=true, metadata is ALWAYS forbidden
	for _, host := range []string{
		"metadata.google.internal:80",
		"METADATA.GOOGLE.INTERNAL.:80",
		"metadata.goog:80",
		"metadata:80",
		"instance-data:80",
		"instance-data.ec2.internal:80",
	} {
		t.Run(host, func(t *testing.T) {
			conn, err := dial(context.Background(), "tcp", host)
			if conn != nil {
				_ = conn.Close()
			}
			var blocked *BlockedError
			if !errors.As(err, &blocked) || blocked.Class != Forbidden {
				t.Fatalf("DialContext(%q) = %v, want Forbidden BlockedError before DNS", host, err)
			}
		})
	}
}

func TestProxied_NilProxyDoesNotPanicAndBlocksDNSRebinding(t *testing.T) {
	origLookup := lookupIPAddr
	defer func() { lookupIPAddr = origLookup }()

	callCount := 0
	lookupIPAddr = func(_ context.Context, host string) ([]net.IPAddr, error) {
		callCount++
		if callCount == 1 {
			return []net.IPAddr{{IP: net.ParseIP("93.184.216.34")}}, nil
		}
		// Second resolution rebinds to AWS/GCP cloud metadata IP.
		return []net.IPAddr{{IP: net.ParseIP("169.254.169.254")}}, nil
	}

	// nil proxy must never panic and still enforce checkHost fail-closed.
	_, pick := Proxied(net.Dialer{}, false, nil)

	req1, _ := http.NewRequestWithContext(context.Background(), http.MethodGet, "https://rebind.example.test/v1", nil)
	if u, err := pick(req1); err != nil || u != nil {
		t.Fatalf("first public resolution: pick = (%v, %v), want (nil, nil)", u, err)
	}

	req2, _ := http.NewRequestWithContext(context.Background(), http.MethodGet, "https://rebind.example.test/v1", nil)
	_, err := pick(req2)
	var blocked *BlockedError
	if !errors.As(err, &blocked) || blocked.Class != Forbidden {
		t.Fatalf("DNS rebinding to 169.254.169.254: err = %v, want Forbidden BlockedError", err)
	}
}
