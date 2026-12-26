package server

import (
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"regexp"
	"slices"
	"strings"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

// optionsFor makes the options of a picture or sound call ready for p, before a check
// reads them. The gateway's own fields go out of them, as on chat. For a provider of
// another API all of them do, and leftOut names them.
func optionsFor(p providers.Provider, options models.MediaOptions, leftOut *[]string) models.MediaOptions {
	stripOwnFields(options)
	if !takesMediaOptions(p) {
		*leftOut = append(*leftOut, options.Names()...)
		return nil
	}
	return options
}

// formOptionsFor is optionsFor for a form.
func formOptionsFor(p providers.Provider, options models.FormOptions, leftOut *[]string) models.FormOptions {
	delete(options, "session_id")
	var metadata []string
	for _, value := range options["metadata"] {
		own := models.MediaOptions{"metadata": json.RawMessage(value)}
		if stripOwnFields(own); own["metadata"] != nil {
			metadata = append(metadata, string(own["metadata"]))
		}
	}
	if delete(options, "metadata"); metadata != nil {
		options["metadata"] = metadata
	}
	if !takesMediaOptions(p) {
		*leftOut = append(*leftOut, options.Names()...)
		return nil
	}
	return options
}

func stripOwnFields(options models.MediaOptions) {
	delete(options, "session_id")
	stripAgentMetadata(&models.ChatCompletionRequest{Extra: options})
}

func takesMediaOptions(p providers.Provider) bool {
	takes, ok := p.(interface{ TakesMediaOptions() bool })
	return ok && takes.TakesMediaOptions()
}

// sendWithOptions makes a picture or sound call with the options that the gateway does
// not know (names), where p takes them. They are left out, as all of them were before
// the gateway sent any, on credits, whose price does not count them, and for a provider
// of another API. A provider that refuses the request is asked once more without the one
// option that it names, when it names one, and then without any, so that no option costs
// a call that is answered without it. left is what the call did not carry, with leftOut
// (nameLeftOut).
func sendWithOptions[T any](rc *models.RequestContext, p providers.Provider, names, leftOut []string, call func(names []string) (T, error)) (answer T, left []string, err error) {
	sent := names
	if !takesMediaOptions(p) || credentialType(rc) == models.CredentialManaged {
		sent = nil
	}
	answer, err = call(sent)
	if refused, named := refusedRequest(err, sent); refused && len(sent) > 1 && named != "" {
		sent = slices.DeleteFunc(slices.Clone(sent), func(name string) bool { return name == named })
		answer, err = call(sent)
	}
	if refused, _ := refusedRequest(err, sent); refused && len(sent) > 0 {
		sent = nil
		answer, err = call(nil)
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

// refusedRequest reports whether err is a provider's refusal of the request itself, and
// which of names it is about, when the provider names one.
func refusedRequest(err error, names []string) (refused bool, named string) {
	var apiErr *models.APIError
	if !errors.As(err, &apiErr) {
		return false, ""
	}
	status := apiErr.ProviderStatus
	if status == 0 {
		status = apiErr.UpstreamStatus
	}
	if status != http.StatusBadRequest && status != http.StatusUnprocessableEntity {
		return false, ""
	}
	if param := apiErr.ProviderParam; param != "" {
		param = strings.TrimSuffix(param, "[]")
		for _, name := range names { // the field, or a place in it: metadata.team, include[0]
			if rest, ok := strings.CutPrefix(param, strings.TrimSuffix(name, "[]")); ok && (rest == "" || rest[0] == '.' || rest[0] == '[') {
				return true, name
			}
		}
		return true, ""
	}
	for _, word := range optionWord.FindAllString(apiErr.Message, -1) {
		if slices.Contains(names, word) && word != named {
			if named != "" {
				return true, "" // two of them: which one is not said
			}
			named = word
		}
	}
	return true, named
}

var optionWord = regexp.MustCompile(`[A-Za-z0-9_]+`)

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
// not carry all of the transcript, such as the times of its words, and for whisper-1,
// which has no stream: the vendor ignores stream there. Such a transcript is answered as
// it is.
func transcriptEvents(req *models.TranscriptionRequest, resp *models.TranscriptionResponse) []map[string]any {
	if req.Model[strings.LastIndexByte(req.Model, '/')+1:] == "whisper-1" || req.ResponseFormat == "verbose_json" {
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
