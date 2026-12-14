package netguard

import (
	"net"
	"testing"
)

func TestSIITTranslatedIPv4Blocked(t *testing.T) {
	// RFC 2765 SIIT translated metadata IP 169.254.169.254 -> ::ffff:0:a9fe:a9fe
	ip := net.ParseIP("::ffff:0:a9fe:a9fe")
	if ip == nil {
		t.Fatalf("failed to parse SIIT IPv6 address")
	}
	class := Classify(ip)
	if class == Public {
		t.Fatalf("SIIT translated metadata address %s was classified as Public, want non-Public", ip)
	}
	// RFC 2765 SIIT translated loopback 127.0.0.1 -> ::ffff:0:7f00:1
	lb := net.ParseIP("::ffff:0:7f00:1")
	if lb == nil {
		t.Fatalf("failed to parse SIIT loopback address")
	}
	// SIIT sits in the forbidden zero block ::/8, stricter than the loopback
	// address it carries; neither class is ever allowed.
	if got := Classify(lb); got != Forbidden {
		t.Fatalf("SIIT translated loopback %s: got %v, want Forbidden", lb, got)
	}
}
