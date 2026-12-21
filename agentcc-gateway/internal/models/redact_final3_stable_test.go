package models

import (
	"strconv"
	"strings"
	"testing"
)

// decodeJSONEscapesOnce undoes one level of JSON string escaping: \/, \\,
// \", \n and \uXXXX. Any other byte is kept.
func decodeJSONEscapesOnce(s string) string {
	var b strings.Builder
	for i := 0; i < len(s); i++ {
		if s[i] != '\\' || i+1 >= len(s) {
			b.WriteByte(s[i])
			continue
		}
		switch c := s[i+1]; c {
		case '/', '\\', '"':
			b.WriteByte(c)
			i++
		case 'n':
			b.WriteByte('\n')
			i++
		case 'u':
			if i+6 <= len(s) {
				if v, err := strconv.ParseUint(s[i+2:i+6], 16, 16); err == nil {
					b.WriteRune(rune(v))
					i += 5
					continue
				}
			}
			b.WriteByte(s[i])
		default:
			b.WriteByte(s[i])
		}
	}
	return b.String()
}

// decodeUntilStable undoes JSON escaping until a pass changes nothing, as a
// client that decodes the message, then the body held in it, and so on, does.
func decodeUntilStable(s string) string {
	for i := 0; i < 16; i++ {
		d := decodeJSONEscapesOnce(s)
		if d == s {
			return s
		}
		s = d
	}
	return s
}

// escapeMixed escapes s once as a JSON string's text, with "/" written as \/
// or \u002f and "&" as \u0026 or as itself, by turns, so one URL carries
// mixed forms (\\u0026 next to \/ after a second pass, and so on).
func escapeMixed(s string, turn int) string {
	var b strings.Builder
	for i := 0; i < len(s); i++ {
		switch c := s[i]; c {
		case '\\':
			b.WriteString(`\\`)
		case '"':
			b.WriteString(`\"`)
		case '/':
			if (i+turn)%2 == 0 {
				b.WriteString(`\/`)
			} else {
				b.WriteString(`\u002f`)
			}
		case '&':
			if (i+turn)%3 == 0 {
				b.WriteByte('&')
			} else {
				b.WriteString(`\u0026`)
			}
		default:
			b.WriteByte(c)
		}
	}
	return b.String()
}

// However many times a URL was escaped, and in whatever mix of forms, the
// message decoded again and again until it no longer changes holds no
// credential.
func TestRedactCredentials_NoCredentialAfterDecodingUntilStable(t *testing.T) {
	plains := []string{
		`Post "https://svc:SYNTHPWstable0901@provider.invalid/v1?alt=1&key=SYNTHKEYstable0901&page=2": EOF`,
		`GET https://SYNTHUTstable0902@provider.invalid/v1/x?alt=sse&access_token=SYNTHATstable0902 refused`,
		`blob https://provider.invalid/c?sv=1&sig=SYNTHSIGstable0903&api_key=SYNTHAKstable0903 expired`,
		`parse "https://svc:SYNTHPWstable0904%zz@provider.invalid/v1?session=SYNTHSESSstable0904": invalid URL escape "%zz"`,
	}
	for level := 1; level <= 4; level++ {
		for turn := 0; turn < 3; turn++ {
			for i, plain := range plains {
				in := plain
				for l := 0; l < level; l++ {
					in = escapeMixed(in, turn+l)
				}
				body := `{"detail":"` + in + `"}`
				got := RedactCredentials(body)
				decoded := decodeUntilStable(got)
				if decodeUntilStable(body) == decoded {
					t.Errorf("level %d turn %d case %d: nothing was redacted", level, turn, i)
				}
				if strings.Contains(decoded, "SYNTH") {
					t.Errorf("level %d turn %d case %d: a credential is back after decoding:\n in:      %s\n out:     %s\n decoded: %s", level, turn, i, body, got, decoded)
				}
				if !strings.Contains(decoded, "provider.invalid") {
					t.Errorf("level %d turn %d case %d: the host was lost: %s", level, turn, i, decoded)
				}
			}
		}
	}
}
