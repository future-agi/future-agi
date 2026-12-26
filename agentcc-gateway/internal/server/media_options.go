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

// sendWithOptions makes a picture or sound call with the options that the gateway does
// not know (names), where p takes them. They are left out, as all of them were before
// the gateway sent any, on credits, whose price does not count them, and for a provider
// of another API. A provider that refuses the request with them is asked once more
// without, so that no call that was answered before is refused for them. What the call
// did not carry stands in x-agentcc-translation-drops.
func sendWithOptions[T any](rc *models.RequestContext, p providers.Provider, names, leftOut []string, call func(with bool) (T, error)) (T, error) {
	takes, ok := p.(interface{ TakesMediaOptions() bool })
	with := len(names) > 0 && ok && takes.TakesMediaOptions() && credentialType(rc) != models.CredentialManaged
	answer, err := call(with)
	if err != nil && with && refusedRequest(err) {
		with = false
		answer, err = call(false)
	}
	if !with {
		leftOut = append(slices.Clone(leftOut), names...)
	}
	if len(leftOut) > 0 {
		rc.SetRouteDrops(readableNames(leftOut))
	}
	return answer, err
}

// readableNames is the caller's names as a response header can carry them.
func readableNames(names []string) []string {
	readable := make([]string, 0, min(len(names), 20))
	for _, name := range names[:min(len(names), 20)] {
		if !optionName.MatchString(name) {
			name = "a field with another name"
		}
		readable = append(readable, name)
	}
	return readable
}

var optionName = regexp.MustCompile(`^[A-Za-z0-9_.\[\]-]{1,64}$`)

// refusedRequest reports whether err is a provider's refusal of the request itself.
func refusedRequest(err error) bool {
	var apiErr *models.APIError
	if !errors.As(err, &apiErr) {
		return false
	}
	status := apiErr.ProviderStatus
	if status == 0 {
		status = apiErr.UpstreamStatus
	}
	return status == http.StatusBadRequest || status == http.StatusUnprocessableEntity
}

// transcriptionOptions is the fields of a transcription's form that the gateway does
// not know, and whether the caller asked for a stream.
func transcriptionOptions(form url.Values) (options models.FormOptions, stream bool) {
	known := []string{"model", "language", "prompt", "response_format", "temperature", "timestamp_granularities[]", "stream"}
	for name, values := range form {
		if len(values) == 0 || slices.Contains(known, name) {
			continue
		}
		if options == nil {
			options = models.FormOptions{}
		}
		options[name] = values
	}
	return options, strings.EqualFold(form.Get("stream"), "true")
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

// transcriptEvents is the events of a transcript in JSON: its segments when it names
// the speakers, else its text, and then the end. nil for one in another form, which is
// answered as it is.
func transcriptEvents(resp *models.TranscriptionResponse) []map[string]any {
	var whole struct {
		Text     *string          `json:"text"`
		Segments []map[string]any `json:"segments"`
		Usage    json.RawMessage  `json:"usage"`
	}
	if json.Unmarshal(resp.Body, &whole) != nil || whole.Text == nil {
		return nil
	}
	var events []map[string]any
	for _, segment := range whole.Segments {
		if _, named := segment["speaker"]; named {
			segment["type"] = "transcript.text.segment"
			events = append(events, segment)
		}
	}
	if len(events) == 0 {
		events = append(events, map[string]any{"type": "transcript.text.delta", "delta": *whole.Text})
	}
	done := map[string]any{"type": "transcript.text.done", "text": *whole.Text}
	if len(whole.Usage) > 0 {
		done["usage"] = whole.Usage
	}
	return append(events, done)
}
