package tenancy

import (
	"net/url"
	"regexp"
	"slices"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// addressIn finds an address in an error text, also with its slashes escaped, as
// in a JSON answer that an error repeats.
var addressIn = regexp.MustCompile(`(?i)([a-z][a-z0-9+.-]*):(?:\\*(?:/|u002f)){2}([^\s"'<>]+)`)

// hiddenAddressPart stands where a part of a server's address was.
const hiddenAddressPart = "…"

// withoutAddresses is an error text for last_error and the log. An address in it
// keeps its scheme and host only: a server can have its key in the path, the query
// or the user part of its address, under any name. What the text repeats of the
// address the server is configured with goes too, wherever it stands: a server can
// name the path it was asked for in its own answer.
func withoutAddresses(text, configured string) string {
	text = models.RedactCredentials(text)
	text = addressIn.ReplaceAllStringFunc(text, func(found string) string {
		m := addressIn.FindStringSubmatch(found)
		address := strings.TrimRight(m[2], ":.,;)]")
		host, rest := address, ""
		if i := strings.IndexAny(address, `/\?#`); i >= 0 {
			host, rest = address[:i], address[i:]
		}
		host = host[strings.LastIndexByte(host, '@')+1:]
		if strings.Contains(rest, "@") {
			host = hiddenAddressPart // where the user part ends is not certain
		}
		return m[1] + "://" + host + m[2][len(address):]
	})
	for _, part := range addressParts(configured) {
		text = strings.ReplaceAll(text, part, hiddenAddressPart)
	}
	return text
}

// addressParts are the parts of address that can be a key, as written and as
// decoded, the longest first: the user part, the values of the query, and the
// segments of the path that are longer than a version or a short name.
func addressParts(address string) []string {
	u, err := url.Parse(address)
	if err != nil {
		return nil
	}
	var parts []string
	add := func(least int, values ...string) {
		for _, v := range values {
			if len(v) >= least {
				parts = append(parts, v)
			}
		}
	}
	add(8, strings.Split(u.EscapedPath(), "/")...)
	add(8, strings.Split(u.Path, "/")...)
	add(8, u.Fragment)
	for _, pair := range strings.FieldsFunc(u.RawQuery, func(r rune) bool { return r == '&' || r == ';' }) {
		_, value, _ := strings.Cut(pair, "=")
		add(4, value)
		if decoded, err := url.QueryUnescape(value); err == nil {
			add(4, decoded)
		}
	}
	if u.User != nil {
		password, _ := u.User.Password()
		add(4, u.User.String(), u.User.Username(), password)
	}
	slices.SortFunc(parts, func(a, b string) int { return len(b) - len(a) })
	return slices.Compact(parts)
}
