package azure

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"math/rand/v2"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers/common"
)

const eventSecret = "event-secret"

func chatEvent(data []byte) (models.StreamChunk, *models.APIError, models.StreamChunk, error) {
	return common.ChatEvent(data, func(data []byte) (*models.APIError, models.StreamChunk) {
		return streamErrorEnvelope(data, eventSecret)
	})
}

// chatEventErrorFirst is chatEvent as it was when each event was first decoded to look
// for an error.
func chatEventErrorFirst(data []byte) (chunk models.StreamChunk, failure *models.APIError, evidence models.StreamChunk, err error) {
	if failure, evidence = streamErrorEnvelope(data, eventSecret); failure == nil {
		err = json.Unmarshal(data, &chunk)
	}
	return chunk, failure, evidence, err
}

// sameError leaves out the offset in the data, which nothing reads: json.Unmarshal
// counts it without the white space before the value.
func sameError(got, want error) bool {
	return reflect.TypeOf(got) == reflect.TypeOf(want) && fmt.Sprint(got) == fmt.Sprint(want)
}

// sameEvent compares what a reader uses: the error with its evidence or, without one,
// the chunk and why it is none.
func sameEvent(t *testing.T, data []byte) {
	t.Helper()
	chunk, failure, evidence, err := chatEvent(data)
	wantChunk, wantFailure, wantEvidence, wantErr := chatEventErrorFirst(data)
	if !reflect.DeepEqual(failure, wantFailure) || !reflect.DeepEqual(evidence, wantEvidence) {
		t.Fatalf("%q: error %+v with %+v, want %+v with %+v", data, failure, evidence, wantFailure, wantEvidence)
	}
	if failure == nil && (!reflect.DeepEqual(chunk, wantChunk) || !sameError(err, wantErr)) {
		t.Fatalf("%q: chunk %+v, %v; want %+v, %v", data, chunk, err, wantChunk, wantErr)
	}
}

var (
	eventNames = []string{
		`error`, `Error`, `ERROR`, `\u0065rror`, `err\u006Fr`, `errors`, `err or`, "err\xffor",
		`id`, `model`, `Model`, `mode\u006c`, `usage`, `Usage`, `provider`, `choices`, `created`, `citations`, `object`,
	}
	eventValues = []string{
		`null`, `{}`, `{"message":"m"}`, `{"message":"key event-secret","type":"invalid_request_error","code":400}`,
		`{"message":7}`, `{"message":"m","code":502,"metadata":{"reasons":["r"]}}`, `{"Message":"m"}`, `"text"`, `""`, `7`, `false`, `[]`,
		`[{"index":0,"text":"t","delta":{"content":"hi"},"finish_reason":"stop"}]`, `[{"delta":7}]`,
		`{"prompt_tokens":3,"completion_tokens":4,"cost":"invalid"}`, `{"prompt_tokens":3,"cache_creation_input_tokens":0,"other":1}`,
	}
)

func randomEvent(r *rand.Rand) string {
	var fields []string
	for range r.IntN(5) {
		fields = append(fields, `"`+eventNames[r.IntN(len(eventNames))]+`": `+eventValues[r.IntN(len(eventValues))])
	}
	return "{" + strings.Join(fields, " ,") + "}"
}

func TestAnEventIsReadAsWhenItsErrorWasReadFirst(t *testing.T) {
	const chunk = `"id":"c1","object":"chat.completion.chunk","created":1,"model":"m","choices":[{"index":0,"delta":{"content":"hi"}}]`
	for _, data := range []string{
		``, ` `, `null`, ` null `, `nul`, `[]`, `7`, `"error"`, `{`, `{}`, " {\t} ", `{} {}`, `{}x`, `{"id":"a"}]`,
		`{"error":{"message":"m"}`, `{"error":{"message":"m"}}x`, `{` + chunk + `}`, ` {` + chunk + `} `, ` 7`, `{` + chunk + `} {}`,
	} {
		sameEvent(t, []byte(data))
	}
	for _, name := range eventNames {
		for _, value := range eventValues {
			field := `"` + name + `":` + value
			sameEvent(t, []byte(`{`+field+`}`))
			sameEvent(t, []byte(`{`+field+`,`+chunk+`}`))
			sameEvent(t, []byte(`{`+chunk+`,`+field+`}`))
			for _, second := range eventValues {
				sameEvent(t, []byte(`{`+field+`,"`+name+`":`+second+`}`))
				sameEvent(t, []byte(`{`+field+`,"error":`+second+`}`))
			}
		}
	}
	r := rand.New(rand.NewPCG(1, 2))
	for range 20_000 {
		event := randomEvent(r)
		sameEvent(t, []byte(event))
		sameEvent(t, []byte(event[:r.IntN(len(event))]))
	}
}

// The error that ends a stream does not name the provider's key.
func TestTheErrorOfAStreamNamesNoKey(t *testing.T) {
	ts := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.Header().Set("Content-Type", "text/event-stream")
		io.WriteString(w, `data: {"error":{"message":"refused for test-api-key"}}`+"\n\n")
	}))
	defer ts.Close()
	chunks, errs := newTestProvider(t, ts.URL).StreamChatCompletion(context.Background(), &models.ChatCompletionRequest{Model: "gpt-4o"})
	for range chunks {
	}
	const want = "refused for REDACTED"
	if err := <-errs; err == nil || !strings.Contains(err.Error(), want) {
		t.Errorf("%v, want %q", err, want)
	}
}
