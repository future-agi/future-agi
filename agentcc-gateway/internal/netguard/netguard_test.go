package netguard

import (
	"context"
	"errors"
	"net"
	"strings"
	"testing"
)

func TestCheck(t *testing.T) {
	tests := []struct {
		address      string
		denied       bool // without the opt-in
		allowPrivate bool // still refused with it
	}{
		{"203.0.113.7:443", false, false},
		{"[2606:4700::1111]:443", false, false},
		{"10.1.2.3:8080", true, false},
		{"100.64.0.1:80", true, false},
		{"[fd12:3456::1]:8000", true, false},
		{"[fec0::1]:8000", true, false},
		{"[feff:ffff:ffff:ffff:ffff:ffff:ffff:ffff]:80", true, false},
		{"[febf:ffff::1]:80", true, true},
		{"127.0.0.1:8080", true, true},
		{"[::1]:8080", true, true},
		{"[::ffff:127.0.0.1]:80", true, true},
		{"169.254.169.254:80", true, true},
		{"[::ffff:169.254.169.254]:80", true, true},
		{"[fe80::1%lo0]:80", true, true},
		{"100.100.100.200:80", true, true},
		{"168.63.129.16:80", true, true},
		{"[fd00:ec2::254]:80", true, true},
		{"[fd00:ec2::23]:80", true, true},
		{"[fd00:ec2:ffff::1]:80", true, true},
		{"[fd00:c1::a9fe:a9fe]:80", true, true},
		{"[fd00:ec3::1]:80", true, false},
		{"[fd20:ce::254]:80", true, true},
		{"[64:ff9b::cb00:7107]:443", false, false}, // NAT64 of 203.0.113.7
		{"[64:ff9b::a01:203]:80", true, false},     // NAT64 of 10.1.2.3
		{"[64:ff9b::7f00:1]:80", true, true},       // NAT64 of 127.0.0.1
		{"[64:ff9b::a9fe:a9fe]:80", true, true},    // NAT64 of 169.254.169.254
		{"[64:ff9b:1::a01:203]:80", true, true},    // local-use NAT64
		{"[2001::1]:80", true, true},
		{"[2001:0:4136:e378:8000:63bf:3fff:fdd2]:80", true, true},
		{"[2002:7f00:1::]:80", true, true},
		{"[2002:a9fe:a9fe::1]:80", true, true},
		{"[2002:6464:64c8::]:80", true, true},
		{"[2002:a83f:8110::]:80", true, true},
		{"[2002:c0a8:101::]:80", true, false},
		{"[2002:808:808::]:443", false, false},
		{"[::7f00:1]:80", true, true},
		{"[::808:808]:443", true, true},
		{"[::ffff:0:7f00:1]:80", true, true},
		{"[::ffff:0:808:808]:443", true, true},
		{"[::1:0:0:1]:80", true, true},
		{"[::ffff:8.8.8.8]:443", false, false},
		{"[fe00::1]:80", true, false},
		{"[fe7f:ffff:ffff:ffff:ffff:ffff:ffff:ffff]:80", true, false},
		{"[2001:db8::1]:80", true, false},
		{"[2001:db9::1]:443", false, false},
		{"[3fff::1]:80", true, false},
		{"[3fff:fff:ffff:ffff:ffff:ffff:ffff:ffff]:80", true, false},
		{"[3fff:1000::1]:443", false, false},
		{"255.255.255.255:80", true, true},
		{"0.0.0.0:80", true, true},
		{"not-an-ip:80", true, true},
		{"no-port", true, true},
	}
	for _, tt := range tests {
		t.Run(tt.address, func(t *testing.T) {
			for _, c := range []struct {
				allowPrivate bool
				want         bool
			}{{false, tt.denied}, {true, tt.allowPrivate}} {
				err := check(tt.address, c.allowPrivate)
				var blocked *BlockedError
				if got := errors.As(err, &blocked); got != c.want {
					t.Errorf("check(%q, allowPrivate=%v) = %v, want refused=%v", tt.address, c.allowPrivate, err, c.want)
				}
			}
		})
	}
}

// The check sees the address the dialer connects to, whatever name it was
// given, and the error leaves that address out: it can reach the API caller
// who chose the name.
func TestDialerRefusesBeforeConnecting(t *testing.T) {
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer ln.Close()
	_, port, _ := net.SplitHostPort(ln.Addr().String())

	_, err = DialContext(net.Dialer{}, true)(context.Background(), "tcp", net.JoinHostPort("localhost", port))

	var blocked *BlockedError
	if !errors.As(err, &blocked) || blocked.Class != Loopback {
		t.Fatalf("Dial = %v, want a loopback *BlockedError", err)
	}
	if msg := err.Error(); strings.Contains(msg, "127.0.0.1") || strings.Contains(msg, "::1") {
		t.Errorf("Dial error %q names the address localhost resolved to", msg)
	}
}

func TestClassifyIPv6SpecialRanges(t *testing.T) {
	tests := []struct {
		address string
		want    Class
	}{
		{"::1", Loopback},
		{"::", Forbidden},
		{"::7f00:1", Forbidden},
		{"::808:808", Forbidden},
		{"::ffff:0:7f00:1", Forbidden},
		{"::ffff:0:808:808", Forbidden},
		{"::1:0:0:1", Forbidden},
		{"::ffff:127.0.0.1", Loopback},
		{"::ffff:169.254.169.254", Forbidden},
		{"::ffff:10.0.0.5", Private},
		{"::ffff:8.8.8.8", Public},
		{"2001::", Forbidden},
		{"2001:0:4136:e378:8000:63bf:3fff:fdd2", Forbidden},
		{"2001:0:ffff:ffff:ffff:ffff:ffff:ffff", Forbidden},
		{"2002::", Forbidden},
		{"2002:7f00:1::", Loopback},
		{"2002:a9fe:a9fe::1", Forbidden},
		{"2002:6464:64c8::", Forbidden},
		{"2002:a83f:8110::", Forbidden},
		{"2002:c0a8:101::", Private},
		{"2002:a01:203::", Private},
		{"2002:808:808::", Public},
		{"fe00::", Private},
		{"fe00::1", Private},
		{"fe7f:ffff:ffff:ffff:ffff:ffff:ffff:ffff", Private},
		{"2001:db8::", Private},
		{"2001:db8::1", Private},
		{"2001:db8:ffff:ffff:ffff:ffff:ffff:ffff", Private},
		{"2001:db9::1", Public},
		{"3fff::", Private},
		{"3fff::1", Private},
		{"3fff:fff:ffff:ffff:ffff:ffff:ffff:ffff", Private},
		{"3ffe::1", Public},
		{"3fff:1000::1", Public},
	}
	for _, tt := range tests {
		ip := net.ParseIP(tt.address)
		if ip == nil {
			t.Fatalf("net.ParseIP(%q) = nil", tt.address)
		}
		if got := Classify(ip); got != tt.want {
			t.Errorf("Classify(%s) = %v, want %v", tt.address, got, tt.want)
		}
	}
}
