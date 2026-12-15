package capability

import (
	"encoding/json"
	"regexp"
	"strings"
)

const keyRedacted = "[redacted]"

// keyScrubber removes a managed key, and any token shaped like it, from text
// a vendor sent back. A vendor's error body can echo the key it was sent, or
// a decoy of the same shape; neither may reach the caller, the attempt
// record, a log line or a settlement. The shape is the key's own literal
// prefix (through its first '-' or '_') followed by a run of key characters.
type keyScrubber struct {
	exact string
	shape *regexp.Regexp
}

func newKeyScrubber(key string, shaped bool) keyScrubber {
	s := keyScrubber{exact: key}
	if !shaped {
		return s
	}
	if i := strings.IndexAny(key, "-_"); i > 0 && i+1 < len(key) {
		s.shape = regexp.MustCompile(regexp.QuoteMeta(key[:i+1]) + `[A-Za-z0-9_-]{6,}`)
	}
	return s
}

func (s keyScrubber) active() bool { return s.exact != "" }

func (s keyScrubber) text(in string) string {
	if !s.active() {
		return in
	}
	in = strings.ReplaceAll(in, s.exact, keyRedacted)
	if s.shape != nil {
		in = s.shape.ReplaceAllString(in, keyRedacted)
	}
	return in
}

func (s keyScrubber) body(in json.RawMessage) json.RawMessage {
	if !s.active() || len(in) == 0 {
		return in
	}
	out := s.text(string(in))
	if json.Valid([]byte(out)) {
		return json.RawMessage(out)
	}
	return in
}

// err returns err with the key scrubbed from its message. A VendorError keeps
// its status and flags; any other error that mentions the key becomes one.
func (s keyScrubber) err(err error) error {
	if err == nil || !s.active() {
		return err
	}
	if ve, ok := err.(*VendorError); ok {
		if scrubbed := s.text(ve.Message); scrubbed != ve.Message {
			cp := *ve
			cp.Message = scrubbed
			return &cp
		}
		return err
	}
	if msg := err.Error(); s.text(msg) != msg {
		return &VendorError{Message: s.text(msg)}
	}
	return err
}
