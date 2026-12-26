package models

import (
	"bytes"
	"encoding/json"
	"slices"
	"strings"
)

// MediaOptions are the fields of a picture or speech request that the gateway has no
// field for, by name, as the caller sent them (background, instructions). They go to a
// provider of the same API.
type MediaOptions map[string]json.RawMessage

// FormOptions are MediaOptions of a transcription, whose fields are a form's.
type FormOptions map[string][]string

// Names are the options' names, in order.
func (o MediaOptions) Names() []string { return sortedNames(o) }

// Names are the options' names, in order.
func (o FormOptions) Names() []string { return sortedNames(o) }

func sortedNames[V any](options map[string]V) []string {
	names := make([]string, 0, len(options))
	for name := range options {
		names = append(names, name)
	}
	slices.Sort(names)
	return names
}

// takeMediaOptions is the fields of body beside known. stream is taken out: the gateway
// answers a stream itself, from the whole answer.
func takeMediaOptions(body []byte, known ...string) (options MediaOptions, stream bool) {
	if json.Unmarshal(body, &options) != nil {
		return nil, false
	}
	for name, value := range options {
		same := func(other string) bool { return strings.EqualFold(name, other) }
		switch {
		case name == "stream":
			stream = string(bytes.TrimSpace(value)) == "true"
			delete(options, name)
		case slices.ContainsFunc(known, same), string(bytes.TrimSpace(value)) == "null":
			delete(options, name)
		}
	}
	return options, stream
}

// withMediaOptions is the JSON object known with the options beside its own fields.
func withMediaOptions(known []byte, options MediaOptions) ([]byte, error) {
	if len(options) == 0 {
		return known, nil
	}
	fields := map[string]json.RawMessage{}
	for name, value := range options {
		fields[name] = value
	}
	if err := json.Unmarshal(known, &fields); err != nil {
		return nil, err
	}
	return json.Marshal(fields)
}

// UnmarshalJSON reads the request and keeps the options.
func (r *ImageRequest) UnmarshalJSON(body []byte) error {
	type plain ImageRequest
	if err := json.Unmarshal(body, (*plain)(r)); err != nil {
		return err
	}
	r.Options, r.Stream = takeMediaOptions(body, "model", "prompt", "n", "size", "quality", "response_format", "style", "user")
	if _, asked := r.Options["partial_images"]; asked { // pictures on the way are of a stream of the provider's
		delete(r.Options, "partial_images")
		r.LeftOut = []string{"partial_images"}
	}
	return nil
}

// MarshalJSON writes the request with its options.
func (r ImageRequest) MarshalJSON() ([]byte, error) {
	type plain ImageRequest
	known, err := json.Marshal(plain(r))
	if err != nil {
		return nil, err
	}
	return withMediaOptions(known, r.Options)
}

// UnmarshalJSON reads the request and keeps the options.
func (r *SpeechRequest) UnmarshalJSON(body []byte) error {
	type plain SpeechRequest
	if err := json.Unmarshal(body, (*plain)(r)); err != nil {
		return err
	}
	r.Options, _ = takeMediaOptions(body, "model", "input", "voice", "response_format", "speed")
	return nil
}

// MarshalJSON writes the request with its options.
func (r SpeechRequest) MarshalJSON() ([]byte, error) {
	type plain SpeechRequest
	known, err := json.Marshal(plain(r))
	if err != nil {
		return nil, err
	}
	return withMediaOptions(known, r.Options)
}
