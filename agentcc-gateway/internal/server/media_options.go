package server

import (
	"cmp"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"net/http"
	"net/url"
	"regexp"
	"slices"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/requestview"
)

// optionsFor makes the options of a picture or speech call ready for p, before a check
// reads them. The gateway's own fields go out of them, as on chat, and those that p is not
// known to take (keepDocumented). leftOut names the latter.
func optionsFor(p providers.Provider, call models.MediaCall, options models.MediaOptions, leftOut *[]string) models.MediaOptions {
	stripOwnFields(options)
	leaveOutRouting(options, leftOut)
	keepDocumented(p, call, options, leftOut)
	if _, all := mediaOptionsOf(p, call); !all && call == models.PictureCall && options["output_format"] != nil {
		var format string
		if json.Unmarshal(options["output_format"], &format) != nil || !slices.Contains(pictureFormats, format) {
			delete(options, "output_format")
			*leftOut = append(*leftOut, "output_format")
		}
	}
	return options
}

// pictureFormats are the formats that cost what a picture of this size and quality does,
// which is what the recorded cost has. An svg is written by a second model, and a gif has 9
// pictures or more.
var pictureFormats = []string{"png", "jpeg", "webp"}

// keepOptions is optionsFor for the request r with body. It gets the room for the texts that
// the caller's checks read in what is left of the options, or says why the request has to be
// refused (routeRefusal).
func (h *Handlers) keepOptions(ctx context.Context, r *http.Request, body []byte, p providers.Provider, call models.MediaCall, options *models.MediaOptions, leftOut *[]string) *models.APIError {
	*options = optionsFor(p, call, *options, leftOut)
	checks := checksOfCaller(h.engine)(r)
	if checks == middleware.NoChecks {
		return nil
	}
	var texts middleware.OptionTexts
	texts.All, texts.Empty, texts.Bytes = requestview.OptionTexts(*options)
	return middleware.RoomForOptionTexts(ctx, checks, texts, int64(len(body)))
}

// mediaOptionsOf is what p says of the options of a call (openai.Provider.MediaOptions). A
// provider of another API takes none.
func mediaOptionsOf(p providers.Provider, call models.MediaCall) (documented []string, all bool) {
	if takes, ok := p.(interface {
		MediaOptions(models.MediaCall) ([]string, bool)
	}); ok {
		return takes.MediaOptions(call)
	}
	return nil, false
}

// keepDocumented leaves in options what p's own pages name for call, so that no field
// costs a call that was answered without it. The others are named in leftOut.
func keepDocumented[M ~map[string]V, V any](p providers.Provider, call models.MediaCall, options M, leftOut *[]string) {
	documented, all := mediaOptionsOf(p, call)
	for _, name := range slices.Sorted(maps.Keys(options)) {
		if !all && !slices.Contains(documented, optionOf(name)) {
			delete(options, name)
			*leftOut = append(*leftOut, name)
		}
	}
}

// formOptionsFor is optionsFor for a form.
func formOptionsFor(p providers.Provider, options models.FormOptions, leftOut *[]string) models.FormOptions {
	for name, values := range options {
		switch {
		case ownFormField.MatchString(name):
			delete(options, name)
		case strings.EqualFold(name, "metadata"):
			var kept []string
			for _, value := range values {
				own := models.MediaOptions{name: json.RawMessage(value)}
				if stripOwnFields(own); own[name] != nil {
					kept = append(kept, string(own[name]))
				}
			}
			if options[name] = kept; kept == nil {
				delete(options, name)
			}
		}
	}
	leaveOutRouting(options, leftOut)
	keepDocumented(p, models.TranscriptionCall, options, leftOut)
	return options
}

// routingFields tell the gateway which providers and models to use on chat. On these
// routes it does not read them, and no provider needs to know them. Nor does one know an
// extra_body: a client that sends it so has meant the fields in it.
var routingFields = []string{"extra_body", "models", "provider", "route", "plugins", "transforms", "preset", "fallbacks", "providerOptions", "provider_options", "caching"}

// leaveOutRouting takes the routing fields out of options, and names them in leftOut.
func leaveOutRouting[M ~map[string]V, V any](options M, leftOut *[]string) {
	for _, name := range slices.Sorted(maps.Keys(options)) {
		if slices.ContainsFunc(routingFields, func(field string) bool { return strings.EqualFold(field, optionOf(name)) }) {
			delete(options, name)
			*leftOut = append(*leftOut, name)
		}
	}
}

// ownFormField is a field of the gateway's own in a form, where a client writes one for
// each value: metadata[agent][run_id].
var ownFormField = regexp.MustCompile(`(?i)^(?:session_id$|metadata(?:\[(?:agent|omega)\]|\.(?:agent|omega)(?:$|[.\[])))`)

func stripOwnFields(options models.MediaOptions) {
	for name, value := range options {
		switch {
		case strings.EqualFold(name, "session_id"):
			delete(options, name)
		case strings.EqualFold(name, "metadata"):
			own := map[string]json.RawMessage{"metadata": value}
			stripAgentMetadata(&models.ChatCompletionRequest{Extra: own})
			if options[name] = own["metadata"]; own["metadata"] == nil {
				delete(options, name)
			}
		}
	}
}

// sendWithOptions makes a picture or sound call with the options names. On Future AGI
// credits it carries none, as before the gateway sent any. A provider that refuses one of
// them by its name is asked once more without it, and when it refuses another one then, a
// last time without any, as before. When that fails too the first refusal is the answer.
// An entry that takes all fields is asked once. left is what the
// call did not carry, with leftOut (nameLeftOut).
func sendWithOptions[T any](rc *models.RequestContext, p providers.Provider, kind models.MediaCall, names, leftOut []string, call func(names []string) (T, error)) (answer T, left []string, err error) {
	sent := names
	if credentialType(rc) == models.CredentialManaged {
		sent = nil
	}
	answer, err = call(sent)
	if _, all := mediaOptionsOf(p, kind); !all {
		if named := refusedOption(err, sent); named != "" {
			without := slices.DeleteFunc(slices.Clone(sent), func(name string) bool { return optionOf(name) == named })
			again, second := call(without)
			if refusedOption(second, without) != "" {
				without = nil
				again, second = call(nil)
			}
			if second == nil {
				answer, sent, err = again, without, nil
			}
		}
	}
	left = slices.Clone(leftOut)
	for _, name := range names {
		if !slices.Contains(sent, name) {
			left = append(left, name)
		}
	}
	nameLeftOut(rc, left)
	return answer, left, err
}

// nameLeftOut names what a call did not carry in x-agentcc-translation-drops, as a header
// can carry it.
func nameLeftOut(rc *models.RequestContext, names []string) {
	const most = 60 // about 4 KB
	readable := make([]string, 0, min(len(names), most)+1)
	for _, name := range names[:min(len(names), most)] {
		if !models.OptionName(name) {
			name = "a field with another name"
		}
		readable = append(readable, name)
	}
	if more := len(names) - most; more > 0 {
		readable = append(readable, fmt.Sprintf("%d more fields", more))
	}
	if len(readable) > 0 {
		rc.SetRouteDrops(readable)
	}
}

// optionOf is the option that name is a part of. A form has a field for each part, and a
// provider can name a place in an option: chunking_strategy[type], include[0].
func optionOf(name string) string {
	if end := strings.IndexAny(name, ".["); end > 0 {
		return name[:end]
	}
	return name
}

// contentCodes are the codes by which OpenAI and Azure refuse what a caller wrote, or the
// picture that came of it. A provider can charge for each try of those.
var contentCodes = []string{"moderation_blocked", "content_policy_violation", "content_filter", "contentfilter"}

// refusedOption is the option of names that a provider's refusal names in its field for
// that (param), or "". Its sentences are not read: they can quote the request, and speak of
// the content in the same words.
func refusedOption(err error, names []string) string {
	var refusal *models.APIError
	if !errors.As(err, &refusal) || slices.Contains(contentCodes, strings.ToLower(refusal.Code)) {
		return ""
	}
	if status := cmp.Or(refusal.ProviderStatus, refusal.UpstreamStatus); status != http.StatusBadRequest && status != http.StatusUnprocessableEntity {
		return ""
	}
	named := optionOf(refusal.ProviderParam)
	if named == "" || !slices.ContainsFunc(names, func(name string) bool { return optionOf(name) == named }) {
		return ""
	}
	return named
}

// transcriptionOptions is the fields of a transcription's form that the gateway does not
// know, and whether the caller asked for a stream. leftOut names the fields that go to no
// provider, files among them.
func transcriptionOptions(r *http.Request) (options models.FormOptions, stream bool, leftOut []string) {
	form := url.Values(r.MultipartForm.Value)
	known := []string{"file", "model", "language", "prompt", "response_format", "temperature", "timestamp_granularities[]"}
	for name, values := range form {
		same := func(other string) bool { return strings.EqualFold(name, other) }
		switch {
		case len(values) == 0 || name == "stream" || slices.Contains(known[1:], name):
		case same("stream") || slices.ContainsFunc(known, same) || !models.OptionName(name):
			leftOut = append(leftOut, name)
		default:
			if options == nil {
				options = models.FormOptions{}
			}
			options[name] = values
		}
	}
	for name := range r.MultipartForm.File {
		if name != "file" {
			leftOut = append(leftOut, name)
		}
	}
	slices.Sort(leftOut)
	return options, strings.EqualFold(form.Get("stream"), "true"), leftOut
}

// writeMediaEvents answers a request that asked for a stream with the events of a
// whole answer.
func writeMediaEvents(w http.ResponseWriter, events []map[string]any) {
	w.Header().Set("Content-Type", "text/event-stream")
	w.Header().Set("Cache-Control", "no-cache")
	w.WriteHeader(http.StatusOK)
	for _, event := range events {
		data, err := json.Marshal(event)
		if err != nil {
			continue
		}
		fmt.Fprintf(w, "event: %s\ndata: %s\n\n", event["type"], data)
	}
}

// imageEvents is image_generation.completed for each picture of resp.
func imageEvents(resp *models.ImageResponse) []map[string]any {
	events := make([]map[string]any, 0, len(resp.Data))
	for i, picture := range resp.Data {
		event := map[string]any{}
		for _, name := range []string{"background", "output_format", "quality", "size"} {
			if value, ok := resp.Extra[name]; ok {
				event[name] = value
			}
		}
		event["type"], event["created_at"], event["b64_json"] = "image_generation.completed", resp.Created, picture.B64JSON
		if picture.B64JSON == "" {
			event["url"] = picture.URL
		}
		if i == len(resp.Data)-1 && resp.Usage != nil {
			event["usage"] = resp.Usage
		}
		events = append(events, event)
	}
	return events
}

// The fields of a transcript that its events carry, and those of a speaker's segment.
var (
	transcriptFields = []string{"text", "usage", "segments"}
	segmentFields    = []string{"id", "type", "speaker", "start", "end", "text"}
)

// transcriptEvents is the events of the transcript that req asked for: its segments when
// it names the speakers, else its text, and then the end. It is nil when the events would
// not carry all of the transcript, such as the times of its words, and for whisper, under
// any name, which has no stream: the vendor ignores stream there. Such a transcript is
// answered as it is.
func transcriptEvents(req *models.TranscriptionRequest, resp *models.TranscriptionResponse) []map[string]any {
	if strings.Contains(strings.ToLower(req.Model), "whisper") || req.ResponseFormat == "verbose_json" {
		return nil
	}
	var fields map[string]json.RawMessage
	var whole struct {
		Text     *string          `json:"text"`
		Segments []map[string]any `json:"segments"`
	}
	if json.Unmarshal(resp.Body, &fields) != nil || json.Unmarshal(resp.Body, &whole) != nil || whole.Text == nil || !onlyFields(fields, transcriptFields) {
		return nil
	}
	var events []map[string]any
	for _, segment := range whole.Segments {
		if _, named := segment["speaker"]; !named || !onlyFields(segment, segmentFields) {
			return nil
		}
		segment["type"] = "transcript.text.segment"
		events = append(events, segment)
	}
	if len(events) == 0 {
		events = append(events, map[string]any{"type": "transcript.text.delta", "delta": *whole.Text})
	}
	done := map[string]any{"type": "transcript.text.done", "text": *whole.Text}
	if usage, ok := fields["usage"]; ok {
		done["usage"] = usage
	}
	return append(events, done)
}

func onlyFields[V any](fields map[string]V, known []string) bool {
	for name := range fields {
		if !slices.Contains(known, name) {
			return false
		}
	}
	return true
}
