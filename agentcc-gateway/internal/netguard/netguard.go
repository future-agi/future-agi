// Package netguard decides which addresses the gateway may connect to when
// someone other than the operator chose the destination: an org's provider
// base_url, or a URL inside a request.
package netguard

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"net"
	"strings"
	"syscall"
)

// Class is what an address is to an outbound connection.
type Class int

const (
	// Public: anywhere else. Always allowed.
	Public Class = iota
	// Private: private and LAN ranges (RFC 1918, CGNAT, unique local, and the
	// deprecated IPv6 site-local fec0::/10, still routed inside some networks),
	// such as a model server on the Docker network. Allowed only if the caller
	// opts in.
	Private
	// Loopback: the gateway itself (in a container, only the container), never
	// a model server. Never allowed.
	Loopback
	// Forbidden: "this network", link-local (cloud metadata answers on
	// 169.254.169.254), multicast, broadcast, and the metadata services that
	// sit inside ranges an operator can open (Alibaba in CGNAT, AWS IMDS over
	// IPv6 in fc00::/7) or in public space (Azure's WireServer). Never allowed.
	Forbidden
)

var (
	forbiddenNets = mustParseCIDRs(
		"0.0.0.0/8", "169.254.0.0/16", "224.0.0.0/4", "240.0.0.0/4", "255.255.255.255/32",
		// Discard-only (RFC 6666).
		"100::/64",
		// ::/8 holds ::, deprecated IPv4-compatible (::/96), IPv4-translated
		// SIIT (::ffff:0:0/96), local-use NAT64 (64:ff9b:1::/48), and the rest
		// of the zero block. ::1 matches loopbackNets first, IPv4-mapped
		// ::ffff:0.0.0.0/96 is unmapped by net.IP.To4, and well-known NAT64
		// (64:ff9b::/96) is unwrapped before this list runs.
		"::/8", "fe80::/10", "ff00::/8",
		"100.100.100.200/32", "192.0.0.192/32", "fd00:ec2::/32", "fd00:c1::a9fe:a9fe/128",
		"fd20:ce::254/128",
		"168.63.129.16/32",
		// Local-use NAT64 (RFC 8215): where the IPv4 address sits varies by
		// network, so the address it reaches cannot be told.
		"64:ff9b:1::/48",
		// Teredo (RFC 4380): tunnels to an obfuscated IPv4 address.
		"2001::/32",
	)

	loopbackNets = mustParseCIDRs("127.0.0.0/8", "::1/128")

	privateNets = mustParseCIDRs(
		"10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10",
		"fc00::/7", "fe00::/9", "fec0::/10",
		"2001:db8::/32", "3fff::/20",
	)

	// The well-known NAT64 prefix (RFC 6052) carries an IPv4 address in its
	// last four bytes, which a NAT64 gateway connects to.
	nat64WellKnown = mustParseCIDRs("64:ff9b::/96")

	// 6to4 (RFC 3056) carries an IPv4 address in bits 16..47 (bytes 2..5).
	sixToFour = mustParseCIDRs("2002::/16")

	// Metadata endpoints by name, refused before any lookup.
	metadataHosts = map[string]bool{
		"metadata":                   true,
		"metadata.google.internal":   true,
		"metadata.goog":              true,
		"instance-data":              true,
		"instance-data.ec2.internal": true,
	}
)

// IsMetadataHost reports whether host is the name of a cloud metadata
// service, in any case and with or without a trailing dot.
func IsMetadataHost(host string) bool {
	return metadataHosts[strings.TrimSuffix(strings.ToLower(host), ".")]
}

func mustParseCIDRs(cidrs ...string) []*net.IPNet {
	nets := make([]*net.IPNet, len(cidrs))
	for i, c := range cidrs {
		_, n, err := net.ParseCIDR(c)
		if err != nil {
			panic(err)
		}
		nets[i] = n
	}
	return nets
}

func inNets(ip net.IP, nets []*net.IPNet) bool {
	for _, n := range nets {
		if n.Contains(ip) {
			return true
		}
	}
	return false
}

// Classify says which class ip is in. IPv4-mapped IPv6 addresses count as
// their IPv4 address (net.IPNet.Contains unmaps them), and so do well-known
// NAT64 addresses (64:ff9b::a.b.c.d) and 6to4 addresses (2002:aabb:ccdd::).
func Classify(ip net.IP) Class {
	if ip.To4() == nil {
		if inNets(ip, nat64WellKnown) {
			return Classify(net.IP(ip.To16()[12:16]))
		}
		if inNets(ip, sixToFour) {
			return Classify(net.IP(ip.To16()[2:6]))
		}
	}
	switch {
	case inNets(ip, loopbackNets):
		return Loopback
	case inNets(ip, forbiddenNets):
		return Forbidden
	case inNets(ip, privateNets):
		return Private
	}
	return Public
}

// Allowed reports whether a connection to an address in class c may go ahead.
func (c Class) Allowed(allowPrivate bool) bool {
	return c == Public || (c == Private && allowPrivate)
}

func (c Class) String() string {
	switch c {
	case Private:
		return "private"
	case Loopback:
		return "loopback"
	case Forbidden:
		return "link-local, metadata, multicast or unspecified"
	default:
		return "public"
	}
}

// BlockedError is a connection a guarded dialer refused.
type BlockedError struct {
	IP    net.IP // nil when the address could not be parsed
	Class Class
}

func (e *BlockedError) Error() string {
	if e.IP == nil {
		if e.Class == Forbidden {
			return "refused to connect: a cloud metadata host"
		}
		return "refused to connect: not an IP address"
	}
	return fmt.Sprintf("refused to connect to %s (%s address)", e.IP, e.Class)
}

// DialContext returns d's DialContext set to refuse connections to any address
// not Allowed. The check runs on the address actually dialled, after DNS, so a
// host that passed an earlier check and now resolves elsewhere (DNS
// rebinding), or a redirect to such a host, is refused too. It replaces
// d.Control.
//
// A refusal is logged with the address, and its error leaves the address out:
// the error can reach the API caller who chose the host, and the address it
// resolved to would map the operator's network for them. errors.As still
// finds the *BlockedError.
func DialContext(d net.Dialer, allowPrivate bool) func(ctx context.Context, network, address string) (net.Conn, error) {
	d.Control = func(_, address string, _ syscall.RawConn) error {
		return check(address, allowPrivate)
	}
	return func(ctx context.Context, network, address string) (net.Conn, error) {
		// Fail closed on cloud metadata hostnames before any DNS lookup so
		// neither DNS exfiltration nor a poisoned resolver can reach them.
		if host, _, splitErr := net.SplitHostPort(address); splitErr == nil && IsMetadataHost(host) {
			blocked := &BlockedError{Class: Forbidden}
			slog.Warn("refused an outbound connection",
				"address", address, "host", host, "class", blocked.Class)
			return nil, &refusedError{blocked}
		}
		conn, err := d.DialContext(ctx, network, address)
		var blocked *BlockedError
		if errors.As(err, &blocked) {
			slog.Warn("refused an outbound connection",
				"address", address, "ip", blocked.IP, "class", blocked.Class)
			return nil, &refusedError{blocked}
		}
		return conn, err
	}
}

// refusedError is a refused connection as the dialer's caller sees it.
type refusedError struct{ blocked *BlockedError }

func (e *refusedError) Error() string {
	return "refused to connect: the destination address is not allowed"
}

func (e *refusedError) Unwrap() error { return e.blocked }

func check(address string, allowPrivate bool) error {
	host, _, err := net.SplitHostPort(address)
	if err != nil {
		return &BlockedError{}
	}
	if i := strings.IndexByte(host, '%'); i >= 0 {
		host = host[:i] // IPv6 zone
	}
	ip := net.ParseIP(host)
	if ip == nil {
		return &BlockedError{}
	}
	if class := Classify(ip); !class.Allowed(allowPrivate) {
		return &BlockedError{IP: ip, Class: class}
	}
	return nil
}
