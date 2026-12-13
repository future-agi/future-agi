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
