package secrets

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"log/slog"
	"maps"
	"math"
	"slices"
	"strings"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// placeMatch is a kind of secret found outside the messages' texts, and where.
// The place is made of fixed words and a tool's number, and nothing else is
// kept: the log says where to look, never what was there.
type placeMatch struct {
	secretType string
	place      string
	sent       bool // the place goes to the provider as it is
}

// maxPlacesNamed bounds how many places one message names, and maxPlacesDetailed
// how many one result details.
const maxPlacesNamed, maxPlacesDetailed = 10, 100

// A text is searched at bytesPerSecond or faster, and JSON is walked at
// walkFactor times that or faster.
const bytesPerSecond, walkFactor = 1_000_000, 10

// placeReader reads the places outside the messages in half of the time that the
// check has left when the messages are done, so that they do not make it run out
// of time: a text that does not fit into what remains is not started, and one
// that takes longer is given up when the half is over (find).
type placeReader struct {
	ctx    context.Context // ends when the half is over
	unread bool            // a place was not read, or not completely
}

// halfTime is a reader for half of the time that ctx has left.
func halfTime(ctx context.Context) (*placeReader, context.CancelFunc) {
	end, limited := ctx.Deadline()
	if !limited {
		return &placeReader{ctx: ctx}, func() {}
	}
	half, cancel := context.WithTimeout(ctx, time.Until(end)/2)
	return &placeReader{ctx: half}, cancel
}

// fits says whether there is time to search n bytes. If not, they are unread.
func (r *placeReader) fits(n int) bool {
	until, limited := r.ctx.Deadline()
	if r.ctx.Err() == nil && (!limited || time.Until(until) >= time.Duration(n)*(time.Second/bytesPerSecond)) {
		return true
	}
	r.unread = true
	return false
}

// walks is fits for JSON whose strings are read one by one.
func (r *placeReader) walks(raw json.RawMessage) bool {
	return len(raw) > 0 && r.fits(len(raw)/walkFactor)
}

// finding is what the search of a text found: the kinds of secret, and the text
// without them if it is rewritten. It is not whole when the time ran out or the
// search failed.
type finding struct {
	types []string
	text  string
	whole bool
}

// maxInline is the size of a text that is searched without a goroutine of its own.
const maxInline = 4 << 10

// find searches text until stop. A search cannot be stopped inside a pattern, and
// on a busy machine a large text takes many times what fits allows for. So its own
// goroutine searches it, and find does not wait for it longer than stop. The
// request can be over before that goroutine is, and its memory in use for another
// one: the goroutine has its own copy of the text and nothing else of the request,
// not its context either.
func (g *SecretsGuardrail) find(stop <-chan struct{}, text string, rem Remediation) finding {
	if len(text) <= maxInline {
		return g.search(stop, text, rem)
	}
	done, own := make(chan finding, 1), strings.Clone(text)
	go func() { done <- g.search(stop, own, rem) }()
	select {
	case f := <-done:
		return f
	case <-stop:
		return finding{}
	}
}

// search finds the secrets in text and rewrites them. With RemediationBlock it
// looks for their kinds alone.
func (g *SecretsGuardrail) search(stop <-chan struct{}, text string, rem Remediation) (f finding) {
	defer func() {
		if recover() != nil {
			slog.Warn("guardrail panicked on a tool or another field of a request", "guardrail", g.Name())
			f = finding{}
		}
	}()
	if rem == RemediationBlock {
		f.types = g.detectKinds(stop, text)
	} else {
		found := g.detectSpans(stop, text, rem)
		f.types, f.text = uniqueTypes(found), applySpanReplacements(text, found)
	}
	f.whole = !stopped(stop)
	return f
}

// rewriteDefinitions rewrites the secrets in the descriptions of req's tools,
// of their parameters and of its response schema, which only the model reads.
// It reads every other place that a check that blocks reads too (names, keys,
// allowed values, stop sequences, links, other fields), and leaves it as it is:
// the caller's code or the provider matches it, so a rewrite would break the
// request. Of a request passed through it also reads what input.Request lacks:
// the read-only view of it (InspectionRequest) and its SentFields. It gives each
// kind of secret once for each place, and says whether a place is unread because
// the time ran out (placeReader). What it rewrote until then stays.
func (g *SecretsGuardrail) rewriteDefinitions(ctx context.Context, input *guardrails.CheckInput, rem Remediation) (all []placeMatch, unread bool) {
	req, inspected := input.Request, input.InspectionRequest
	reader, done := halfTime(ctx)
	defer done()
	search := func(text string, rem Remediation) (f finding) {
		if text != "" && reader.fits(len(text)) {
			f = g.find(reader.ctx.Done(), text, rem)
			reader.unread = reader.unread || !f.whole
		}
		return f
	}
	seen := map[placeMatch]bool{}
	record := func(f finding, place string, sent bool) {
		for _, kind := range f.types {
			if p := (placeMatch{kind, place, sent}); !seen[p] {
				seen[p] = true
				all = append(all, p)
			}
		}
	}
	leave := func(text, place string) { record(search(text, RemediationBlock), place, true) }
	// scan reads a string of the schema that where names, and rewrites a
	// description unless the schema is kept.
	scan := func(where, name string, kept bool) func(string, guardrails.SchemaPlace) string {
		return func(text string, at guardrails.SchemaPlace) string {
			sent, how := kept || at != guardrails.SchemaDescription, rem
			if sent {
				how = RemediationBlock
			}
			found := search(text, how)
			if len(found.types) == 0 {
				return text
			}
			place := where + name + string(at)
			if at == guardrails.SchemaOther {
				place = where + "another " + name + "field"
			}
			record(found, place, sent)
			if sent {
				return text
			}
			return found.text
		}
	}

	type rewriter func(json.RawMessage, func(string, guardrails.SchemaPlace) string) (json.RawMessage, bool)
	rewrite := func(with rewriter, raw json.RawMessage, f func(string, guardrails.SchemaPlace) string) json.RawMessage {
		if reader.walks(raw) {
			raw, _ = with(raw, f)
		}
		return raw
	}
	eachString := func(raw json.RawMessage, place string) { // of any JSON, keys included
		rewrite(guardrails.RewriteSchema, raw, func(text string, _ guardrails.SchemaPlace) string {
			leave(text, place)
			return text
		})
	}

	const response = "response schema, "
	leaveFields := func(req *models.ChatCompletionRequest) {
		for i := range req.Messages {
			m := &req.Messages[i]
			leave(m.Name, "a message's name")
			for _, call := range m.FunctionCalls() {
				leave(call.Name, "a tool call's name")
			}
			if reader.fits(0) && bytes.Contains(m.Content, []byte(`"image_url"`)) {
				if content := withoutInlineData(m.Content); reader.walks(content) {
					eachImageLink(content, func(link string) { leave(link, "an image link") })
				}
			}
		}
		eachString(req.Stop, "stop")
		for _, name := range slices.Sorted(maps.Keys(req.Extra)) {
			switch name {
			case "gemini_response_schema", "gemini_response_json_schema": // the view's names for them
				rewrite(guardrails.RewriteSchema, req.Extra[name], scan(response, "", true))
			default:
				eachString(req.Extra[name], "another field")
			}
		}
	}

	leaveFields(req)
	if inspected != nil && inspected != req {
		// Its tools are req's.
		leaveFields(inspected)
		if f := inspected.ResponseFormat; f != nil {
			rewrite(guardrails.RewriteResponseSchema, f.JSONSchema, scan(response, "", true))
		}
	}
	eachString(input.SentFields.Stop, "stop")
	for _, raw := range input.SentFields.Others {
		eachString(raw, "another field")
	}
	for _, format := range input.SentFields.ResponseSchemas {
		rewrite(guardrails.RewriteResponseSchema, format, scan(response, "", true))
	}
	var tools models.ToolReader
	for i := range req.Tools {
		t, tool := &req.Tools[i], fmt.Sprintf("tool %d, ", i+1)
		if t.Type == "custom" && reader.walks(t.Raw) {
			var custom struct {
				Custom struct{ Name, Description string } `json:"custom"`
			}
			_ = json.Unmarshal(t.Raw, &custom)
			leave(custom.Custom.Name, tool+"name")
			leave(custom.Custom.Description, tool+"description")
		}
		// A tool that is not a plain function is sent as the caller's own bytes.
		kept := len(t.Raw) > 0
		leave(t.Function.Name, tool+"name")
		t.Function.Description = scan(tool, "", kept)(t.Function.Description, guardrails.SchemaDescription)
		t.Function.Parameters = rewrite(guardrails.RewriteSchema, t.Function.Parameters, scan(tool, "parameter ", kept))
		if !kept || !reader.walks(t.Raw) {
			continue
		}
		if readings, _ := tools.Read(*t); len(readings) > 1 { // providers can read it in two ways
			for _, read := range readings {
				leave(read.OwnName(), tool+"name")
				if custom, ok := read.Custom(); ok {
					leave(custom.Description, tool+"description")
				}
				scan(tool, "", true)(read.Function.Description, guardrails.SchemaDescription)
				rewrite(guardrails.RewriteSchema, read.Function.Parameters, scan(tool, "parameter ", true))
			}
		}
	}
	if f := req.ResponseFormat; f != nil {
		f.JSONSchema = rewrite(guardrails.RewriteResponseSchema, f.JSONSchema, scan(response, "", false))
	}
	return all, reader.unread
}

// withoutInlineData is content, a JSON value, without the bytes of the files it
// holds: they are no link, and an image of a megabyte takes tens of
// milliseconds to decode.
func withoutInlineData(content json.RawMessage) json.RawMessage {
	const mark = ";base64,"
	var out json.RawMessage
	for {
		i := bytes.Index(content, []byte(mark))
		if i < 0 {
			return append(out, content...)
		}
		i += len(mark)
		out, content = append(out, content[:i]...), content[i:]
		end := max(bytes.IndexByte(content, '"'), 0)
		if escape := bytes.IndexByte(content[:end], '\\'); escape >= 0 {
			end = escape
		}
		content = content[end:]
	}
}

// result scores and describes what was found in the texts of the messages.
func (g *SecretsGuardrail) result(found []secretMatch) *guardrails.CheckResult {
	if len(found) == 0 {
		return &guardrails.CheckResult{Pass: true, Score: 0}
	}
	details := make([]interface{}, 0, len(found))
	for _, d := range found {
		details = append(details, map[string]interface{}{
			"type":     d.SecretType,
			"redacted": d.Redacted,
			"start":    d.Start,
			"end":      d.End,
		})
	}
	return &guardrails.CheckResult{
		Pass:    false,
		Score:   g.score(len(found)),
		Message: fmt.Sprintf("Secrets detected: %s (%d found)", strings.Join(uniqueTypes(found), ", "), len(found)),
		Details: map[string]interface{}{"secrets_found": len(found), "detections": details},
	}
}

func (g *SecretsGuardrail) score(n int) float64 {
	return math.Min(1.0, float64(n)/float64(g.maxSecrets))
}

// placesResult scores and describes what was found outside the messages.
func (g *SecretsGuardrail) placesResult(places []placeMatch) *guardrails.CheckResult {
	var types, sent []string
	named := map[string]bool{}
	for _, p := range places {
		if !slices.Contains(types, p.secretType) { // a few kinds
			types = append(types, p.secretType)
		}
		if p.sent && !named[p.place] {
			named[p.place] = true
			sent = append(sent, p.place)
		}
	}
	msg := fmt.Sprintf("Secrets detected outside the messages: %s (%d found)", strings.Join(types, ", "), len(places))
	if len(sent) > 0 {
		more := ""
		if len(sent) > maxPlacesNamed {
			sent, more = sent[:maxPlacesNamed], fmt.Sprintf("; and %d more places", len(sent)-maxPlacesNamed)
		}
		msg += "; sent unchanged: " + strings.Join(sent, "; ") + more
	}
	detailed := places[:min(len(places), maxPlacesDetailed)]
	details := make([]interface{}, 0, len(detailed))
	for _, p := range detailed {
		details = append(details, map[string]interface{}{"type": p.secretType, "place": p.place, "sent": p.sent})
	}
	all := map[string]interface{}{"secrets_found": len(places), "detections": details}
	if more := len(places) - len(detailed); more > 0 {
		all["more_places"] = more
	}
	return &guardrails.CheckResult{Pass: false, Score: g.score(len(places)), Message: msg, Details: all}
}
