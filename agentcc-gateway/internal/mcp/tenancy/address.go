package tenancy

import (
	"regexp"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// addressIn finds an address in the text of a settings error, also with its
// slashes escaped, as in JSON.
var addressIn = regexp.MustCompile(`(?i)([a-z][a-z0-9+.-]*):(?:\\*(?:/|u002f)){2}([^\s"'<>]+)`)

// withoutAddresses is the text of a settings error, which the gateway wrote
// itself, for last_error. An address in it keeps its scheme and host only: a
// server can have its key in the path, the query or the user part of its
// address, under any name.
func withoutAddresses(text string) string {
	text = models.RedactCredentials(text)
	return addressIn.ReplaceAllStringFunc(text, func(found string) string {
		m := addressIn.FindStringSubmatch(found)
		address := strings.TrimRight(m[2], ":.,;)]")
		host, rest := address, ""
		if i := strings.IndexAny(address, `/\?#`); i >= 0 {
			host, rest = address[:i], address[i:]
		}
		host = host[strings.LastIndexByte(host, '@')+1:]
		if strings.Contains(rest, "@") {
			host = "…" // where the user part ends is not certain
		}
		return m[1] + "://" + host + m[2][len(address):]
	})
}
