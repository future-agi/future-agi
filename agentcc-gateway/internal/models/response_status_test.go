package models

import (
	"context"
	"errors"
	"testing"
)

// TH-15426: ResponseStatus is the one derivation of the status the gateway
// answered with, read by the request log and the request's SERVER span.
func TestResponseStatus(t *testing.T) {
	cases := []struct {
		name     string
		answer   bool
		err      error
		metadata map[string]string
		timeout  bool
		want     int
	}{
		{name: "answered", answer: true, want: 200},
		{name: "no answer, nothing failed", want: 0},
		{name: "api error", err: ErrUpstreamProvider(503, "down"), want: 502},
		{name: "plain error", err: errors.New("boom"), want: 500},
		{name: "plain error after an answer", answer: true, err: errors.New("post-plugin"), want: 200},
		{name: "non-streamed client abort", err: context.Canceled, metadata: map[string]string{"call_end": "client_cancelled"}, want: 499},
		{name: "client went away during the call", err: ErrUpstreamProvider(0, "reading provider response: context canceled"), metadata: map[string]string{"call_end": "client_cancelled"}, want: 499},
		{name: "timeout before the provider call", timeout: true, want: 408},
		{name: "timeout with its own status", timeout: true, err: ErrUpstreamProvider(504, "slow"), want: 502},
		{name: "client closed the stream", answer: true, metadata: map[string]string{"stream_outcome": "cancelled"}, want: 499},
		{name: "client cancel does not hide a 4xx", err: ErrUnauthorized("bad key"), metadata: map[string]string{"stream_outcome": "cancelled"}, want: 401},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			rc := &RequestContext{Metadata: map[string]string{}, EndpointType: "chat"}
			if tc.answer {
				rc.Response = &ChatCompletionResponse{}
			}
			if tc.err != nil {
				rc.Errors = []error{tc.err}
			}
			for k, v := range tc.metadata {
				rc.Metadata[k] = v
			}
			rc.Flags.Timeout = tc.timeout
			if got := ResponseStatus(rc); got != tc.want {
				t.Fatalf("ResponseStatus = %d, want %d", got, tc.want)
			}
		})
	}
}

func TestAnswerStatusPassThrough(t *testing.T) {
	rc := &RequestContext{Metadata: map[string]string{ResponseStatusMetadataKey: "404"}, EndpointType: "files"}
	if got := AnswerStatus(rc); got != 404 {
		t.Fatalf("AnswerStatus = %d, want the recorded 404", got)
	}
}
