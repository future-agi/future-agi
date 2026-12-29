package credtemplate

import (
	"regexp"
	"slices"
	"strconv"
	"strings"
)

// hostLabelPattern is one label of a DNS host, in lower case: letters,
// digits and hyphens, not starting or ending with a hyphen, at most 63
// characters. An A-label (xn--...) is such a label.
var hostLabelPattern = regexp.MustCompile(`^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$`)

// hostPathPattern is the path a host selector's value may carry after its
// host: segments of unreserved characters only, so no query, escape or
// delimiter rides along.
var hostPathPattern = regexp.MustCompile(`^(/[A-Za-z0-9._~-]*)*$`)

// CheckHostSelector is why value is not an acceptable value of a host
// selector, or "": the customer's own host (a Weaviate cluster URL, a Saleor
// API URL), which the gateway sends only when it is the vendor's. The reason
// names the rule, never a part of the value. The value is held to
//   - https, spelled in lower case, and nothing else;
//   - no user info, no query, no fragment, no backslash and no percent
//     escape, so no other host can hide in it;
//   - no port unless ports lists it (an explicit default port included);
//   - a host that is a DNS name, not an IPv4 or IPv6 literal, with no
//     trailing dot and no empty label, compared in lower case as an
//     A-label: a non-ASCII host is refused, so an IDNA name is written as
//     its xn-- form;
//   - a host equal to one of hosts, or a subdomain of one, on a label
//     boundary ("notvendor.example" is not "vendor.example");
//   - a path, when there is one, of unreserved characters, with no "." or
//     ".." segment.
//
// hosts must be lower-case A-label domains (the manifest holds them to that);
// with none, nothing matches.
func CheckHostSelector(value string, hosts []string, ports []int) string {
	return CheckHostSelectorRule(value, HostRule{Hosts: hosts, Ports: ports})
}

// CheckHostSelectorRule validates a host selector value against rule. When
// rule.SelfHosted is true, any customer-owned multi-label lower-case ASCII
// HTTPS DNS hostname is allowed (blocking IP literals and public demo,
// sandbox, placeholder, or shared public project hosts).
func CheckHostSelectorRule(value string, rule HostRule) string {
	rest, ok := strings.CutPrefix(value, "https://")
	switch {
	case !ok:
		return "is not an https URL (https://, in lower case)"
	case strings.ContainsAny(value, "?#\\%@"):
		return "has user info, a query, a fragment, a backslash or an escape, which a host does not take"
	}
	authority, path, _ := strings.Cut(rest, "/")
	if rest != authority {
		path = "/" + path
	}
	if strings.HasPrefix(authority, "[") {
		return "is an IP address, not a vendor host"
	}
	host, port, hasPort := strings.Cut(authority, ":")
	if hasPort {
		n, err := strconv.Atoi(port)
		// Plain decimal only: Atoi alone would take a sign ("+443"), and a
		// leading zero ("08443") is not how a client writes the port.
		if port == "" || len(port) > 5 || port[0] == '0' || strings.Trim(port, "0123456789") != "" || err != nil || !slices.Contains(rule.Ports, n) {
			return "names a port the vendor does not use"
		}
	}
	host = strings.ToLower(host)
	switch {
	case host == "" || strings.HasSuffix(host, ".") || len(host) > 253:
		return "has no usable host"
	case hostIsIP(host):
		return "is an IP address, not a vendor host"
	}
	for _, label := range strings.Split(host, ".") {
		if !hostLabelPattern.MatchString(label) {
			return "has a host that is not a lower-case DNS name (write an IDNA name as its xn-- form)"
		}
	}
	if rule.SelfHosted {
		if !strings.Contains(host, ".") {
			return "must name a fully qualified domain name for a self-hosted instance"
		}
		if isBlockedSelfHostedTarget(host) {
			return "targets a public demo, sandbox, or placeholder host and cannot receive credentials"
		}
	} else if !slices.ContainsFunc(rule.Hosts, func(h string) bool { return host == h || strings.HasSuffix(host, "."+h) }) {
		return "is not on the vendor's domains (" + strings.Join(rule.Hosts, ", ") + ")"
	}
	if !hostPathPattern.MatchString(path) {
		return "has a path that is not made of unreserved characters"
	}
	for _, seg := range strings.Split(path, "/") {
		if seg == "." || seg == ".." {
			return "has a path with a . or .. segment"
		}
	}
	return ""
}

func isBlockedSelfHostedTarget(host string) bool {
	if host == "localhost" || strings.HasSuffix(host, ".test") || strings.HasSuffix(host, ".invalid") || strings.HasSuffix(host, ".localhost") {
		return false
	}
	switch host {
	case "moodledemo.net", "ci.jenkins.io", "meta.discourse.org", "dev.coder.com",
		"registry.goharbor.io", "try.access.worldpay.com", "codeberg.org",
		"ci.woodpecker-ci.org", "gerrit-review.googlesource.com":
		return true
	}
	if strings.HasSuffix(host, ".moodledemo.net") {
		return true
	}
	for _, label := range strings.Split(host, ".") {
		if label == "demo" || label == "sandbox" || label == "example" ||
			strings.HasPrefix(label, "demo-") || strings.HasPrefix(label, "sandbox-") ||
			strings.HasPrefix(label, "your-") {
			return true
		}
	}
	return false
}

// hostIsIP reports whether host looks like an IP literal in any form a
// client could resolve: its last label is all digits or starts with 0x
// (dotted quad, one integer, hex or octal), or it holds a colon.
func hostIsIP(host string) bool {
	if strings.Contains(host, ":") {
		return true
	}
	last := host[strings.LastIndex(host, ".")+1:]
	if strings.HasPrefix(last, "0x") {
		return true
	}
	return last != "" && strings.Trim(last, "0123456789") == ""
}
