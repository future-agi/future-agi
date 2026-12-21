package restmcp

import (
	"regexp"
	"slices"
	"strconv"
	"strings"
)

// hostLabelRE is one label of a DNS host, in lower case: letters, digits and
// hyphens, not starting or ending with a hyphen, at most 63 characters. An
// A-label (xn--...) is such a label. A host with an uppercase letter, a
// non-ASCII character, an empty label (a leading, trailing or double dot) or
// a longer label does not match: it is refused, never repaired.
var hostLabelRE = regexp.MustCompile(`^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$`)

// selectedHost is a connection's vendor host, as the rule below accepts it.
type selectedHost struct {
	origin string // https://host[:port], exactly the accepted text
	host   string // the host, for attribution
}

// selectHost is why value is not an acceptable host for a rest provider's
// host selector, or "" with the accepted host. The reason names the rule,
// never a part of the value: the value is the connection's own text and may
// carry anything. Checks run in this order:
//
//  1. https, in lower case, and nothing else before the host;
//  2. no user info, path (a trailing slash included), query, fragment,
//     backslash, percent escape, whitespace or control character, so no other
//     host can hide in the text and the host can be cut out of it;
//  3. a host that is a lower-case ASCII DNS name: no empty label (a leading,
//     trailing or double dot), no label over 63 characters, 253 in all;
//  4. not an IP literal, in any spelling a client could resolve: bracketed
//     (a zoned one included), dotted, one integer, hex or octal;
//  5. the host is one of domains or ends with "." and one of them, on a label
//     boundary ("eviladyen.com" is not "adyen.com"); domains are lower-case
//     A-label domains that Compile already holds under the app's
//     vendor.domains;
//  6. a port only if ports lists it: plain decimal, no sign or leading zero.
//
// The dial still goes through the egress guard, which judges the address
// actually connected to (a name that resolves to a private address is
// refused there).
func selectHost(value string, domains []string, ports []int) (selectedHost, string) {
	return selectHostWithMode(value, domains, ports, false)
}

func selectHostWithMode(value string, domains []string, ports []int, selfHosted bool) (selectedHost, string) {
	rest, ok := strings.CutPrefix(value, "https://")
	if !ok {
		return selectedHost{}, "is not an https URL (https://, in lower case)"
	}
	for _, r := range rest {
		switch {
		case r <= ' ' || r == 0x7f:
			return selectedHost{}, "has a space or a control character"
		case strings.ContainsRune("/?#\\%@", r):
			return selectedHost{}, "has user info, a path, a query, a fragment, a backslash or an escape: it must be https://<host> and nothing else"
		}
	}
	if rest == "" || strings.HasPrefix(rest, "[") {
		if rest == "" {
			return selectedHost{}, "names no host"
		}
		return selectedHost{}, "is an IP address, not a vendor host"
	}
	host, port, hasPort := strings.Cut(rest, ":")
	if strings.Contains(port, ":") {
		return selectedHost{}, "is an IP address, not a vendor host"
	}
	if host == "" || len(host) > 253 {
		return selectedHost{}, "has no usable host"
	}
	for _, label := range strings.Split(host, ".") {
		if !hostLabelRE.MatchString(label) {
			return selectedHost{}, "has a host that is not a lower-case ASCII DNS name (no empty or long label; write an IDNA name as its xn-- form)"
		}
	}
	if hostIsIP(host) {
		return selectedHost{}, "is an IP address, not a vendor host"
	}
	if selfHosted {
		if !strings.Contains(host, ".") {
			return selectedHost{}, "must name a fully qualified domain name for a self-hosted instance"
		}
		if isBlockedRuntimeNonCustomerHost(host) {
			return selectedHost{}, "targets a public demo, sandbox, or placeholder host and cannot receive credentials"
		}
	} else if !slices.ContainsFunc(domains, func(d string) bool { return host == d || strings.HasSuffix(host, "."+d) }) {
		return selectedHost{}, "is not on the vendor's domains"
	}
	if hasPort {
		n, err := strconv.Atoi(port)
		if port == "" || len(port) > 5 || port[0] == '0' || strings.Trim(port, "0123456789") != "" || err != nil || !slices.Contains(ports, n) {
			return selectedHost{}, "names a port the vendor does not use"
		}
	}
	return selectedHost{origin: value, host: host}, ""
}

// hostIsIP reports whether host looks like an IP literal in any form a
// client could resolve: its last label is all digits or starts with 0x
// (dotted quad, one integer, hex or octal).
func hostIsIP(host string) bool {
	last := host[strings.LastIndex(host, ".")+1:]
	return strings.HasPrefix(last, "0x") || (last != "" && strings.Trim(last, "0123456789") == "")
}
