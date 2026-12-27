package privacy

import (
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/startregexp"
)

// CredentialPattern is one shape of credential that an upstream may echo in
// an error message or a stdio server may print to stderr. It is the one list
// both the attempt error scrubber (routing/errclass.go) and the stdio stderr
// log (mcp/transport_stdio.go) use, so a new shape is added once.
type CredentialPattern struct {
	Name string
	Re   *startregexp.Regexp
	// Keep is the ReplaceAllString template of the part of a match that
	// stays readable (a key=value pair's name and separator), placed before
	// the marker; "" replaces the whole match.
	Keep string
}

// credentialPatterns are provider API keys, bearer tokens, cloud access keys
// and key=value pairs, including URL query parameters. The key=value pattern
// keeps the field name, so a log still says which field was removed.
var credentialPatterns = []CredentialPattern{
	{Name: "bearer", Re: word([]string{"bearer"}, `(?i)bearer\s+[A-Za-z0-9._~+/=-]+`)},
	{Name: "sk_key", Re: word([]string{"sk-"}, `sk-[A-Za-z0-9_-]{8,}`)},
	{Name: "google_key", Re: word([]string{"AIza"}, `AIza[0-9A-Za-z_-]{20,}`)},
	{Name: "aws_key", Re: word([]string{"AKIA", "ASIA"}, `(?:AKIA|ASIA)[0-9A-Z]{16}\b`)},
	{
		Name: "secret",
		Re:   word([]string{"x-api", "api", "key", "token", "access", "secret", "password"}, `(?i)((?:x-)?api[_-]?key|key|token|access[_-]?token|secret|password)(["']?\s*[:=]\s*["']?)(?:[^\s"'&,;)}\\]|\\[^"\s])+`),
		Keep: "${1}${2}",
	},
}

// word is the pattern expr of whole words, and starts are what a match can start with.
func word(starts []string, expr string) *startregexp.Regexp {
	return startregexp.MustCompile(startregexp.Word, starts, expr)
}

// CredentialPatterns returns the shared credential patterns, in the order
// RedactCredentials applies them.
func CredentialPatterns() []CredentialPattern {
	return append([]CredentialPattern(nil), credentialPatterns...)
}

// RedactCredentials replaces every credential in s with marker(name), name
// being the pattern's; a key=value pair keeps its name and separator.
//
// A credential inside a URL (a query key, a userinfo user:pass or a token
// alone, a query that does not parse) is models.RedactCredentials's: it is the
// one URL rule set, the one every API error body and the request log already
// use, so a URL is redacted the same way whichever sink it leaves by. The
// patterns then cover what is not in a URL.
func RedactCredentials(s string, marker func(name string) string) string {
	s = models.RedactCredentials(s)
	for _, p := range credentialPatterns {
		s = p.Re.ReplaceAllString(s, p.Keep+escapeTemplate(marker(p.Name)))
	}
	return s
}

// escapeTemplate makes a marker literal inside a ReplaceAllString template.
func escapeTemplate(s string) string { return strings.ReplaceAll(s, "$", "$$") }
