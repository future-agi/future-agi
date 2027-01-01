package secrets

import (
	"context"
	"encoding/json"
	"fmt"
	"log/slog"
	"reflect"
	"regexp"
	"runtime"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

const placeSecret = "AKIA" + "QZ7RT2MWX5VB3KNP"

func placeRequest(t testing.TB, rest string) *models.ChatCompletionRequest {
	t.Helper()
	body := `{"model":"m","messages":[{"role":"user","content":"hi"}]` + rest + `}`
	if strings.HasPrefix(rest, `{"model"`) {
		body = rest
	}
	var req models.ChatCompletionRequest
	if err := json.Unmarshal([]byte(strings.ReplaceAll(body, "SECRET", placeSecret)), &req); err != nil {
		t.Fatal(err)
	}
	return &req
}

const (
	toolWithText   = `,"tools":[{"type":"function","function":{"name":"f","description":"use SECRET now","parameters":{"type":"object"}}}]`
	toolWithSchema = `,"tools":[{"type":"function","function":{"name":"f","parameters":{"type":"object","properties":{"a":SCHEMA}}}}]`
)

// A description is rewritten. Every other place that a check with the action
// block reads is sent as it is, and the record names it in fixed words.
func TestSecretsRemediation_PlacesOutsideTheMessages(t *testing.T) {
	param := func(schema string) string { return strings.Replace(toolWithSchema, "SCHEMA", schema, 1) }
	for _, tc := range []struct{ name, rest, sent string }{
		{"tool description", toolWithText, ""},
		{"parameter description", param(`{"type":"string","description":"use SECRET now"}`), ""},
		{"response schema description", `,"response_format":{"type":"json_schema","json_schema":{"name":"r","schema":{"type":"object","description":"use SECRET now"}}}`, ""},
		{"response format description", `,"response_format":{"type":"json_schema","json_schema":{"name":"r","description":"use SECRET now","schema":{"type":"object"}}}`, ""},
		{"tool name", `,"tools":[{"type":"function","function":{"name":"SECRET"}}]`, "tool 1, name"},
		{"second tool's enum", `,"tools":[{"type":"function","function":{"name":"e"}},{"type":"function","function":{"name":"f","parameters":{"enum":["SECRET"]}}}]`, "tool 2, parameter enum"},
		{"const", param(`{"const":"SECRET"}`), "tool 1, parameter const"},
		{"default", param(`{"default":{"description":"SECRET"}}`), "tool 1, parameter default"},
		{"examples", param(`{"examples":["SECRET"]}`), "tool 1, parameter examples"},
		{"parameter name", `,"tools":[{"type":"function","function":{"name":"f","parameters":{"properties":{"SECRET":{}}}}}]`, "tool 1, parameter name"},
		{"another keyword", param(`{"title":"SECRET"}`), "tool 1, another parameter field"},
		{"tool sent as its own bytes", `,"tools":[{"type":"web_search","function":{"name":"f","description":"use SECRET now"}}]`, "tool 1, description"},
		{"response schema enum", `,"response_format":{"type":"json_schema","json_schema":{"name":"r","schema":{"enum":["SECRET"]}}}`, "response schema, enum"},
		{"response schema name", `,"response_format":{"type":"json_schema","json_schema":{"name":"SECRET","schema":{}}}`, "response schema, name"},
		{"response schema keyword", `,"response_format":{"type":"json_schema","json_schema":{"name":"r","schema":{"title":"SECRET"}}}`, "response schema, another field"},
		{"custom tool name", `,"tools":[{"type":"custom","custom":{"name":"SECRET"}}]`, "tool 1, name"},
		{"stop", `,"stop":["SECRET"]`, "stop"},
		{"stop, one string", `,"stop":"SECRET"`, "stop"},
		{"metadata", `,"metadata":{"k":["SECRET"]}`, "another field"},
		{"message name", `{"model":"m","messages":[{"role":"user","name":"SECRET","content":"hi"}]}`, "a message's name"},
		{"tool call name", `{"model":"m","messages":[{"role":"assistant","tool_calls":[{"id":"c","type":"function","function":{"name":"SECRET","arguments":"{}"}}]}]}`, "a tool call's name"},
		{"image link", `{"model":"m","messages":[{"role":"user","content":[{"type":"image_url","image_url":{"url":"https://a.example/i.png?k=SECRET"}}]}]}`, "an image link"},
	} {
		for _, mode := range []struct {
			name   string
			cfg    map[string]interface{}
			action guardrails.Action
			mask   string
		}{
			{"redact", nil, guardrails.ActionRedact, "[REDACTED:aws_access_key]"},
			{"own mask, log", map[string]interface{}{"remediation": "mask"}, guardrails.ActionLog, "***"},
			{"own mask, block", map[string]interface{}{"remediation": "mask"}, guardrails.ActionBlock, "***"},
		} {
			t.Run(tc.name+"/"+mode.name, func(t *testing.T) {
				req := placeRequest(t, tc.rest)
				was, _ := json.Marshal(req)
				cr := New(mode.cfg).Check(context.Background(), &guardrails.CheckInput{Request: req, Action: mode.action})
				is, _ := json.Marshal(req)
				want := string(was)
				if tc.sent == "" {
					want = strings.ReplaceAll(want, placeSecret, mode.mask)
				}
				if string(is) != want {
					t.Errorf("request %s\nwant %s", is, want)
				}
				if mode.action == guardrails.ActionBlock && tc.sent != "" {
					if cr.Pass || cr.Score != 1 || cr.Err != nil || cr.Message != "Secrets detected: aws_access_key (1 found)" {
						t.Errorf("pass %v, score %v, err %v, message %q, want %q", cr.Pass, cr.Score, cr.Err, cr.Message, "Secrets detected: aws_access_key (1 found)")
					}
					if cr.Places == nil {
						t.Fatalf("places nil: want the place outside the messages recorded")
					}
				} else if !cr.Pass || cr.Score != 0 || cr.Places == nil {
					t.Fatalf("pass %v, score %v, places %v: a place outside the messages must not count for them", cr.Pass, cr.Score, cr.Places)
				}
				cr = cr.Places
				message := "Secrets detected outside the messages: aws_access_key (1 found)"
				if tc.sent != "" {
					message += "; sent unchanged: " + tc.sent
				}
				if cr.Pass || cr.Score != 1 || cr.Err != nil || cr.Message != message {
					t.Errorf("pass %v, score %v, err %v, message %q, want %q", cr.Pass, cr.Score, cr.Err, cr.Message, message)
				}
				if record := fmt.Sprint(cr); strings.Contains(record, "AKIA") || strings.Contains(record, "3KNP") || strings.Contains(record, "start") {
					t.Errorf("the record holds a piece of the value or its position: %s", record)
				}
			})
		}
	}
}

// Under block, a secret in a message refuses the request as before, and what is
// elsewhere counts for neither the score nor the text of the refusal.
func TestSecretsRemediation_BlockCountsTheMessagesAlone(t *testing.T) {
	req := placeRequest(t, `{"model":"m","messages":[{"role":"user","content":"SECRET"}]`+toolWithText+`,"stop":"SECRET"}`)
	cr := New(map[string]interface{}{"remediation": "mask", "max_secrets": 4}).Check(context.Background(), &guardrails.CheckInput{Request: req, Action: guardrails.ActionBlock})
	if cr.Pass || cr.Score != 0.25 || cr.Message != "Secrets detected: aws_access_key (1 found)" {
		t.Errorf("pass %v, score %v, message %q", cr.Pass, cr.Score, cr.Message)
	}
}

func TestSecretsRemediation_NamesAPlaceOnceAndNotTooMany(t *testing.T) {
	var tools []string
	for range maxPlacesNamed + 3 {
		tools = append(tools, `{"type":"function","function":{"name":"f","parameters":{"enum":["SECRET","SECRET"]}}}`)
	}
	req := placeRequest(t, `,"tools":[`+strings.Join(tools, ",")+`]`)
	msg := New(nil).Check(context.Background(), &guardrails.CheckInput{Request: req, Action: guardrails.ActionRedact}).Places.Message
	if strings.Count(msg, "tool ") != maxPlacesNamed || strings.Count(msg, "tool 1,") != 1 || !strings.HasSuffix(msg, "; and 3 more places") {
		t.Errorf("message %q", msg)
	}
}

// The bytes of an image are not a link. The link beside it is read, also after a
// text that looks like such bytes.
func TestSecretsRemediation_ReadsLinksAndNotInlineImages(t *testing.T) {
	const inline, link = `{"type":"image_url","image_url":{"url":"data:image/png;base64,/SECRET/"}}`, `{"type":"image_url","image_url":{"url":"https://a.example/?k=SECRET"}}`
	for _, tc := range []struct {
		name, parts string
		none        bool
	}{
		{"an inline image", inline, true},
		{"a link after it", inline + "," + link, false},
		{"a link before it", link + "," + inline, false},
		{"a text with the mark and a quote", `{"type":"text","text":"a;base64,b\\\"c"},` + link, false},
	} {
		req := placeRequest(t, `{"model":"m","messages":[{"role":"user","content":[`+tc.parts+`]}]}`)
		cr := New(nil).Check(context.Background(), &guardrails.CheckInput{Request: req, Action: guardrails.ActionRedact})
		if !cr.Pass || (cr.Places == nil) != tc.none || !tc.none && !strings.HasSuffix(cr.Places.Message, "sent unchanged: an image link") {
			t.Errorf("%s: pass %v, places %+v", tc.name, cr.Pass, cr.Places)
		}
	}
}

func BenchmarkSecretsRedactTools(b *testing.B) {
	for _, c := range []struct{ tools, params int }{{0, 0}, {2, 2}, {10, 2}, {10, 8}, {50, 2}} {
		var tools, props []string
		for p := range c.params {
			props = append(props, fmt.Sprintf(`"p%d":{"type":"string","description":"note: the name of the city to look up","enum":["c","f"]}`, p))
		}
		for i := range c.tools {
			tools = append(tools, fmt.Sprintf(`{"type":"function","function":{"name":"f%d","description":%q,"parameters":{"type":"object","properties":{%s}}}}`,
				i, strings.Repeat("look up the weather of a city: ", 8), strings.Join(props, ",")))
		}
		req := placeRequest(b, `{"model":"m","messages":[{"role":"system","content":"`+strings.Repeat("be kind and short. ", 40)+`"}],"tools":[`+strings.Join(tools, ",")+`]}`)
		g := New(nil)
		b.Run(fmt.Sprintf("tools=%d/params=%d", c.tools, c.params), func(b *testing.B) {
			for b.Loop() {
				g.Check(context.Background(), &guardrails.CheckInput{Request: req, Action: guardrails.ActionRedact})
			}
		})
	}
}

// Of the inspection view, a check that rewrites reads the fields the request
// lacks, its response schema too.
func TestSecretsRewrite_ReadsTheInspectionViewsFields(t *testing.T) {
	request := func() *models.ChatCompletionRequest {
		return &models.ChatCompletionRequest{Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"hi"`)}}}
	}
	for name, tc := range map[string]struct {
		set  func(*models.ChatCompletionRequest)
		want string
	}{
		"stop": {func(r *models.ChatCompletionRequest) { r.Stop = json.RawMessage(`["` + placeSecret + `"]`) }, "sent unchanged: stop"},
		"metadata": {func(r *models.ChatCompletionRequest) {
			r.Extra = map[string]json.RawMessage{"metadata": json.RawMessage(`{"k":"` + placeSecret + `"}`)}
		}, "sent unchanged: another field"},
		"response schema": {func(r *models.ChatCompletionRequest) {
			r.ResponseFormat = &models.ResponseFormat{Type: "json_schema", JSONSchema: json.RawMessage(`{"schema":{"description":"` + placeSecret + `"}}`)}
		}, "sent unchanged: response schema, description"},
		"response schema under Gemini's name": {func(r *models.ChatCompletionRequest) {
			r.Extra = map[string]json.RawMessage{"gemini_response_json_schema": json.RawMessage(`{"properties":{"a":{"enum":["` + placeSecret + `"]}}}`)}
		}, "sent unchanged: response schema, enum"},
	} {
		t.Run(name, func(t *testing.T) {
			inspected := request()
			tc.set(inspected)
			res := New(map[string]interface{}{"remediation": "redact"}).Check(context.Background(), &guardrails.CheckInput{Request: request(), InspectionRequest: inspected, Action: guardrails.ActionRedact})
			if res = res.Places; res == nil || !strings.Contains(res.Message, "(1 found)") || !strings.Contains(res.Message, tc.want) || strings.Contains(res.Message, placeSecret) {
				t.Errorf("places %+v, want %q", res, tc.want)
			}
		})
	}
}

// functions is a request with a secret in its message and one tool for each of
// descriptions.
func functions(names bool, descriptions ...string) *models.ChatCompletionRequest {
	req := &models.ChatCompletionRequest{Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"my ` + placeSecret + `"`)}}}
	for _, d := range descriptions {
		tool := models.Tool{Type: "function", Function: models.ToolFunction{Name: "f", Description: d}}
		if names {
			tool.Function.Name = placeSecret
		}
		req.Tools = append(req.Tools, tool)
	}
	return req
}

const nearMiss = "password: x secret= "

// A text that does not fit into half of the time left is not started. The
// messages and the other descriptions are rewritten.
func TestSecretsRewrite_LeavesATextThatDoesNotFit(t *testing.T) {
	large := strings.Repeat(nearMiss, 3_000_000/len(nearMiss))
	for name, limit := range map[string]time.Duration{"5 s": 5 * time.Second, "no limit": 0} {
		ctx, text := context.Background(), large
		if limit > 0 {
			timed, cancel := context.WithTimeout(ctx, limit)
			defer cancel()
			ctx = timed
		} else {
			text = strings.Repeat("be kind ", 3_000_000/8)
		}
		req := functions(false, "use "+placeSecret, text, "or "+placeSecret)
		start := time.Now()
		res := New(nil).Check(ctx, &guardrails.CheckInput{Request: req, Action: guardrails.ActionRedact})
		if took := time.Since(start); limit > 0 && took > limit/5 {
			t.Errorf("%s: it took %s, so it read the large text", name, took)
		}
		const mask = "[REDACTED:aws_access_key]"
		if got := string(req.Messages[0].Content); res.Err != nil || got != `"my `+mask+`"` || req.Tools[0].Function.Description != "use "+mask || req.Tools[2].Function.Description != "or "+mask {
			t.Errorf("%s: error %v, message %s, descriptions %q and %q", name, res.Err, got, req.Tools[0].Function.Description, req.Tools[2].Function.Description)
		}
		if res.Unread != (limit > 0) || req.Tools[1].Function.Description != text {
			t.Errorf("%s: unread %v", name, res.Unread)
		}
	}
}

// The check returns before its deadline however much there is to read, with
// what it rewrote until then.
func TestSecretsRewrite_ReturnsBeforeItsDeadline(t *testing.T) {
	descriptions := []string{"use " + placeSecret}
	for range 20_000 {
		descriptions = append(descriptions, strings.Repeat(nearMiss, 100))
	}
	req := functions(false, descriptions...)
	ctx, cancel := context.WithTimeout(context.Background(), time.Second)
	defer cancel()
	res := New(nil).Check(ctx, &guardrails.CheckInput{Request: req, Action: guardrails.ActionRedact})
	if err := ctx.Err(); err != nil || res.Err != nil || !res.Unread {
		t.Errorf("context %v, error %v, unread %v", err, res.Err, res.Unread)
	}
	if got := req.Tools[0].Function.Description; strings.Contains(got, placeSecret) {
		t.Errorf("first description %q", got)
	}
}

// A search that takes longer than the time that is left, or that panics, costs
// what it searched and nothing else: the check returns in time with the messages
// and the description before it rewritten.
func TestSecretsRewrite_GivesUpASearch(t *testing.T) {
	for name, bad := range map[string]secretDetector{
		// Over a second for the text: the pattern has a thousand states.
		"too slow": {secretType: "bad", pattern: regexp.MustCompile(`(?:z?){1000}y`), needs: []string{"zz"}},
		"a panic":  {secretType: "bad", needs: []string{"zz"}},
	} {
		for size, text := range map[string]string{"large": strings.Repeat("z", 90_000), "short": "zz"} {
			if name == "too slow" && size == "short" {
				continue
			}
			g := New(nil)
			g.detectors = append(g.detectors, bad)
			req := functions(false, "use "+placeSecret, text, "or "+placeSecret)
			ctx, cancel := context.WithTimeout(context.Background(), 1200*time.Millisecond)
			res := g.Check(ctx, &guardrails.CheckInput{Request: req, Action: guardrails.ActionRedact})
			if err := ctx.Err(); err != nil || res.Err != nil || !res.Unread || res.Places == nil {
				t.Errorf("%s, %s: context %v, error %v, unread %v, places %v", name, size, err, res.Err, res.Unread, res.Places)
			}
			cancel()
			for i, want := range map[int]bool{0: false, 2: name == "too slow"} { // with no time left the last one stays
				if got := strings.Contains(req.Tools[i].Function.Description, placeSecret); got != want {
					t.Errorf("%s, %s: description %d holds the secret: %v, want %v", name, size, i, got, want)
				}
			}
			if strings.Contains(string(req.Messages[0].Content), placeSecret) || req.Tools[1].Function.Description != text {
				t.Errorf("%s, %s: message %s", name, size, req.Messages[0].Content)
			}
		}
	}
}

// searches is how many goroutines search a text now.
func searches() int {
	stacks := make([]byte, 4<<20)
	return strings.Count(string(stacks[:runtime.Stack(stacks, true)]), ".(*SecretsGuardrail).search(")
}

// awaitSearches waits until no goroutine searches, and gives the most there were
// at one time.
func awaitSearches(t *testing.T) (most int) {
	t.Helper()
	for end := time.Now().Add(2 * time.Minute); time.Now().Before(end); time.Sleep(5 * time.Millisecond) {
		n := searches()
		if n == 0 {
			return most
		}
		most = max(most, n)
	}
	t.Fatal("a search does not end")
	return 0
}

// endless names a deadline and never ends: a check gives up a search in time for
// it, and a busy machine that takes longer to return fails no test.
type endless struct {
	context.Context
	deadline time.Time
}

func (e endless) Deadline() (time.Time, bool) { return e.deadline, true }

// Of a check whose time ran out one search is left, however many texts and
// patterns there are, and it starts no other pattern. It goes on when the request
// is over and the next one has its memory.
func TestSecretsRewrite_LeavesOneSearchBehind(t *testing.T) {
	awaitSearches(t) // of other tests
	logs, previous := &strings.Builder{}, slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(logs, nil)))
	defer slog.SetDefault(previous)
	large := strings.Repeat("z", 60_000)
	quoted := json.RawMessage(`"` + large + `"`)
	for name, set := range map[string]func(*models.ChatCompletionRequest){
		"rewritten": func(r *models.ChatCompletionRequest) {
			r.Tools = functions(false, large, large, large).Tools
		},
		"sent as it is": func(r *models.ChatCompletionRequest) {
			r.Stop, r.Extra = quoted, map[string]json.RawMessage{"a": quoted, "b": quoted}
		},
	} {
		g := New(nil)
		// The second one panics if it is run.
		g.detectors = append(g.detectors, secretDetector{secretType: "slow", pattern: regexp.MustCompile(`(?:z?){1000}y`), needs: []string{"zz"}},
			secretDetector{secretType: "next", needs: []string{"zz"}})
		rc := models.AcquireRequestContext()
		rc.Request = functions(false)
		set(rc.Request)
		ctx := endless{context.Background(), time.Now().Add(800 * time.Millisecond)}
		res := g.Check(ctx, &guardrails.CheckInput{Request: rc.Request, Action: guardrails.ActionRedact})
		if n := searches(); res.Err != nil || !res.Unread || n != 1 {
			t.Errorf("%s: error %v, unread %v, %d searches left, want 1", name, res.Err, res.Unread, n)
		}
		over := rc.Request
		rc.Release()
		*over = models.ChatCompletionRequest{}
		next := models.AcquireRequestContext()
		next.Request = functions(false, "use "+placeSecret)
		res = New(nil).Check(context.Background(), &guardrails.CheckInput{Request: next.Request, Action: guardrails.ActionRedact})
		if n := searches(); n != 1 {
			t.Errorf("%s: %d searches beside the next request, want 1", name, n)
		}
		if got, _ := json.Marshal(next.Request); res.Unread || strings.Contains(string(got), placeSecret) {
			t.Errorf("%s: unread %v, next request %s", name, res.Unread, got)
		}
		next.Release()
		if most := awaitSearches(t); most > 1 || logs.Len() > 0 {
			t.Errorf("%s: %d searches at one time, log %q", name, most, logs)
		}
	}
}

// A place that is sent as it is and holds several secrets is recorded with every
// kind of them, once each, as a description that is rewritten is.
func TestSecretsRewrite_RecordsEveryKindInAPlace(t *testing.T) {
	text := "sk-svcacct-" + strings.Repeat("Vb5", 12) + " " + placeSecret + " " + placeSecret
	for place, rest := range map[string]string{
		"tool 1, description": `,"tools":[{"type":"function","function":{"name":"f","description":"` + text + `"}}]`,
		"tool 1, name":        `,"tools":[{"type":"function","function":{"name":"` + text + `"}}]`,
		"stop":                `,"stop":["` + text + `"]`,
	} {
		res := New(nil).Check(context.Background(), &guardrails.CheckInput{Request: placeRequest(t, rest), Action: guardrails.ActionRedact})
		sent := place != "tool 1, description"
		want := []interface{}{
			map[string]interface{}{"type": "aws_access_key", "place": place, "sent": sent},
			map[string]interface{}{"type": "openai_key", "place": place, "sent": sent},
		}
		if res.Places == nil || !reflect.DeepEqual(res.Places.Details["detections"], want) {
			t.Errorf("%s: places %+v, want %v", place, res.Places, want)
		}
	}
}

// A run for the messages alone reads nothing else.
func TestSecretsRewrite_MessagesOnly(t *testing.T) {
	req := functions(false, "use "+placeSecret)
	res := New(nil).Check(context.Background(), &guardrails.CheckInput{Request: req, Action: guardrails.ActionRedact, MessagesOnly: true})
	if req.Tools[0].Function.Description != "use "+placeSecret || strings.Contains(string(req.Messages[0].Content), placeSecret) || !strings.Contains(res.Message, "(1 found)") {
		t.Errorf("description %q, message %s, result %q", req.Tools[0].Function.Description, req.Messages[0].Content, res.Message)
	}
}

// A result details at most 100 places and counts the rest. The count and the
// score are of all, and the time grows with the number of places alone.
func TestSecretsRewrite_ManyPlaces(t *testing.T) {
	const tools = 40_000
	start := time.Now()
	res := New(map[string]interface{}{"max_secrets": 4 * tools}).Check(context.Background(),
		&guardrails.CheckInput{Request: functions(true, make([]string, tools)...), Action: guardrails.ActionRedact})
	if took := time.Since(start); took > 5*time.Second {
		t.Errorf("%d places took %s", tools, took)
	}
	if res.Score != 1/float64(4*tools) || res.Details["secrets_found"] != 1 {
		t.Errorf("the messages' score %v and count %v hold more than their one match", res.Score, res.Details["secrets_found"])
	}
	res = res.Places
	details, _ := res.Details["detections"].([]interface{})
	if len(details) != 100 || res.Details["more_places"] != tools-100 || res.Details["secrets_found"] != tools || res.Score != 0.25 {
		t.Errorf("%d details, more %v, found %v, score %v", len(details), res.Details["more_places"], res.Details["secrets_found"], res.Score)
	}
	if !strings.Contains(res.Message, "tool 10, name; and 39990 more places") || strings.Contains(res.Message, "tool 11,") {
		t.Errorf("message %q", res.Message)
	}
}
