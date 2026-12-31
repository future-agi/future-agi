package modeldb

import (
	"encoding/json"
	"io/fs"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

// calendarPath is the shipped calendar, relative to this package.
const calendarPath = "../../catalog/deprecations.json"

func loadCalendar(t *testing.T) *Deprecations {
	t.Helper()
	data, err := os.ReadFile(calendarPath)
	if err != nil {
		t.Fatalf("read %s: %v", calendarPath, err)
	}
	cal, err := ParseDeprecations(data)
	if err != nil {
		t.Fatalf("parse %s: %v", calendarPath, err)
	}
	return cal
}

func day(s string) time.Time {
	t, err := time.Parse(time.RFC3339, s)
	if err != nil {
		panic(err)
	}
	return t
}

// A model past its shutdown date is refused (the request path answers 410
// model_expired with this reason); one before it, one a host still
// serves, and one the calendar does not list are not.
func TestShutdownModelRejected(t *testing.T) {
	cal := loadCalendar(t)
	today := day("2026-10-16T12:00:00Z")

	for _, tc := range []struct{ host, model, date, replacement string }{
		{OpenAIAPI, "dall-e-3", "2026-05-12", "gpt-image-2"},
		{"", "gemini/imagen-4.0-generate-001", "2026-08-17", "gemini-3.1-flash-image"},
		{"gemini", "imagen-4.0-generate-001", "2026-08-17", "gemini-3.1-flash-image"},
	} {
		d, gone := cal.ShutDown(tc.host, tc.model, today)
		if !gone {
			t.Errorf("%s via %q: not refused on %s, want refused (shut down %s)", tc.model, tc.host, today.Format(time.DateOnly), tc.date)
			continue
		}
		if d.ShutdownDate != tc.date || d.Replacement != tc.replacement {
			t.Errorf("%s: entry = %s → %s, want %s → %s", tc.model, d.ShutdownDate, d.Replacement, tc.date, tc.replacement)
		}
		if r := d.Reason(); !strings.Contains(r, tc.date) || !strings.Contains(r, tc.replacement) {
			t.Errorf("%s: reason %q names neither the date nor the replacement", tc.model, r)
		}
	}

	// gpt-image-1 serves through 2026-10-22 and is refused from the start of
	// 2026-10-23 (UTC).
	if _, gone := cal.ShutDown(OpenAIAPI, "gpt-image-1", day("2026-10-22T23:59:59Z")); gone {
		t.Error("gpt-image-1 refused on 2026-10-22, the day before its shutdown")
	}
	if _, gone := cal.ShutDown(OpenAIAPI, "gpt-image-1", day("2026-10-23T00:00:00Z")); !gone {
		t.Error("gpt-image-1 not refused on its shutdown date 2026-10-23")
	}

	// Azure retires gpt-image-1-mini later than OpenAI does.
	dec := day("2026-12-15T00:00:00Z")
	if _, gone := cal.ShutDown(OpenAIAPI, "gpt-image-1-mini", dec); !gone {
		t.Error("OpenAI gpt-image-1-mini not refused after 2026-12-01")
	}
	if _, gone := cal.ShutDown("azure", "gpt-image-1-mini", dec); gone {
		t.Error("Azure gpt-image-1-mini refused before Azure's 2027-04-07 retirement")
	}
	if _, gone := cal.ShutDown("azure", "gpt-image-1-mini", day("2027-04-07T00:00:00Z")); !gone {
		t.Error("Azure gpt-image-1-mini not refused on 2027-04-07")
	}

	// Vertex still serves Imagen 4, which only the Gemini API shut down; the
	// replacements and unlisted models are never refused.
	for _, tc := range []struct{ host, model string }{
		{"vertex", "imagen-4.0-generate-001"},
		// A provider named "gemini" on Vertex AI: the model's provider-ID
		// prefix is not the host.
		{"vertex", "gemini/imagen-4.0-generate-001"},
		{OpenAIAPI, "gpt-image-2"},
		// OpenAI's day says nothing about another address, nor about Azure.
		{"openai", "dall-e-3"},
		{"azure", "dall-e-3"},
		{"", "openai/dall-e-3"},
		{"gemini", "gemini-3.1-flash-image"},
		{OpenAIAPI, "gpt-4o"},
	} {
		if d, gone := cal.ShutDown(tc.host, tc.model, today); gone {
			t.Errorf("%s via %s refused: %s", tc.model, tc.host, d.Reason())
		}
	}
	var none *Deprecations
	if _, gone := none.ShutDown(OpenAIAPI, "dall-e-3", today); gone {
		t.Error("an empty calendar refused a model")
	}
}

// The 7ea00101ef pricing refresh changed these dates after the calendar
// was authored. Pin both sides of each UTC boundary, including host-specific
// Azure dates and the Gemini/Vertex spellings of the same image model.
func TestShutdownCalendarRefreshedDates(t *testing.T) {
	cal := loadCalendar(t)
	for _, tc := range []struct{ host, model, date, replacement string }{
		{"azure", "gpt-image-1.5", "2027-03-01", "gpt-image-2.6-flare"},
		{"azure", "gpt-image-1.5-2025-12-16", "2027-03-01", "gpt-image-2.6-flare"},
		{"azure", "gpt-image-1-mini", "2027-03-01", "gpt-image-2.6-flare"},
		{"", "azure/gpt-image-1.5", "2027-03-01", "gpt-image-2.6-flare"},
		{"", "azure/gpt-image-1.5-2025-12-16", "2027-03-01", "gpt-image-2.6-flare"},
		{"gemini", "gemini-2.5-flash-image", "2027-03-15", "gemini-3.1-flash-image"},
		{"vertex", "gemini/gemini-2.5-flash-image", "2027-03-15", "gemini-3.1-flash-image"},
	} {
		t.Run(tc.host+"/"+tc.model, func(t *testing.T) {
			shutdown := day(tc.date + "T00:00:00Z")
			if d, gone := cal.ShutDown(tc.host, tc.model, shutdown.Add(-time.Nanosecond)); gone {
				t.Fatalf("refused before shutdown: %s", d.Reason())
			}
			d, gone := cal.ShutDown(tc.host, tc.model, shutdown)
			if !gone || d.ShutdownDate != tc.date || d.Replacement != tc.replacement {
				t.Fatalf("at shutdown: gone=%v date=%q replacement=%q, want true %q %q", gone, d.ShutdownDate, d.Replacement, tc.date, tc.replacement)
			}
			if reason := d.Reason(); !strings.Contains(reason, tc.date) || !strings.Contains(reason, tc.replacement) {
				t.Errorf("reason %q must name date %s and replacement %s", reason, tc.date, tc.replacement)
			}
		})
	}

	// The vendor's December 1 date must not shadow Azure's, which is in March.
	for _, model := range []string{"gpt-image-1.5", "gpt-image-1.5-2025-12-16"} {
		now := day("2026-12-01T00:00:00Z")
		if _, gone := cal.ShutDown(OpenAIAPI, model, now); !gone {
			t.Errorf("OpenAI %s must be shut down on December 1", model)
		}
		if d, gone := cal.ShutDown("azure", model, now); gone {
			t.Errorf("Azure %s must still serve on December 1: %s", model, d.Reason())
		}
	}
}

// The host a lookup takes is the provider's type, never its gateway ID: an
// Azure provider an org named "azure-eastus" still gets Azure's later
// retirement of gpt-image-1-mini, and a Gemini-format provider on Vertex AI
// still serves Imagen 4, which only the Gemini API shut down.
func TestDeprecationHostIsTheProviderType(t *testing.T) {
	cal := loadCalendar(t)
	dec := day("2026-12-15T00:00:00Z")

	for _, tc := range []struct{ format, baseURL, want string }{
		{"azure", "https://acme-eastus.openai.azure.com", "azure"},
		{" Azure ", "https://acme.openai.azure.com", "azure"},
		{"openai", "https://api.openai.com", "openai"},
		{"gemini", "https://generativelanguage.googleapis.com", "gemini"},
		{"gemini", "https://us-central1-aiplatform.googleapis.com/v1/projects/p/locations/us-central1", "vertex"},
		{"openai", "https://us-central1-aiplatform.googleapis.com/v1/projects/p/locations/us-central1/endpoints/openapi", "openai"},
		// "google" is the registry's alias of the Gemini adapter.
		{"google", "https://generativelanguage.googleapis.com", "gemini"},
		{"google", "https://us-central1-aiplatform.googleapis.com/v1/projects/p/locations/us-central1", "vertex"},
	} {
		if got := DeprecationHost(tc.format, tc.baseURL); got != tc.want {
			t.Errorf("DeprecationHost(%q, %q) = %q, want %q", tc.format, tc.baseURL, got, tc.want)
		}
	}

	// The org's Azure provider "azure-eastus": its ID misses the Azure
	// entry, its type finds Azure's.
	april := day("2027-04-07T00:00:00Z")
	if _, gone := cal.ShutDown("azure-eastus", "gpt-image-1-mini", april); gone {
		t.Error("the provider ID unexpectedly matched the Azure entry; this test no longer shows why the type is needed")
	}
	host := DeprecationHost("azure", "https://acme-eastus.openai.azure.com")
	if _, gone := cal.ShutDown(host, "gpt-image-1-mini", april); !gone {
		t.Errorf("Azure gpt-image-1-mini not refused on 2027-04-07 through host %q", host)
	}
	if d, gone := cal.ShutDown(host, "gpt-image-1-mini", dec); gone {
		t.Errorf("Azure gpt-image-1-mini refused on 2026-12-15 through host %q: %s", host, d.Reason())
	}

	today := day("2026-10-16T12:00:00Z")
	vertex := DeprecationHost("gemini", "https://us-central1-aiplatform.googleapis.com/v1/projects/p/locations/us-central1")
	if d, gone := cal.ShutDown(vertex, "imagen-4.0-generate-001", today); gone {
		t.Errorf("Imagen 4 refused on Vertex AI: %s", d.Reason())
	}
	if _, gone := cal.ShutDown(DeprecationHost("gemini", "https://generativelanguage.googleapis.com"), "imagen-4.0-generate-001", today); !gone {
		t.Error("Imagen 4 not refused on the Gemini API after 2026-08-17")
	}
}

// No gateway default names an OpenAI image model that is shut down or about
// to be: the calendar carries gpt-image-1 (2026-10-23), gpt-image-1.5 and
// gpt-image-1-mini (2026-12-01) and dall-e-3 (2026-05-12), and no non-test
// Go file under internal/ quotes any model id the calendar lists. (No
// gateway file holds an OpenAI image default today; this keeps one from
// arriving with a model that is going away.) Code that must name a retired
// id on purpose, such as a map from a retired id to its replacement, marks
// that line with calendarAllowMarker and a reason.
func TestOpenAIImageDefaultNotDeprecated(t *testing.T) {
	cal := loadCalendar(t)
	for model, date := range map[string]string{
		"gpt-image-1":      "2026-10-23",
		"gpt-image-1.5":    "2026-12-01",
		"gpt-image-1-mini": "2026-12-01",
		"dall-e-3":         "2026-05-12",
	} {
		d, ok := cal.Lookup(OpenAIAPI, model)
		if !ok || d.ShutdownDate != date {
			t.Errorf("calendar: %s = %q (listed %v), want %s", model, d.ShutdownDate, ok, date)
		}
	}

	var quoted []string
	for key, d := range cal.byKey {
		if d.VendorRefuses {
			continue // it can go on after the day, so code may name it
		}
		quoted = append(quoted, `"`+key[strings.LastIndexByte(key, '/')+1:]+`"`)
	}
	err := filepath.WalkDir("..", func(path string, e fs.DirEntry, err error) error {
		if err != nil || e.IsDir() || !strings.HasSuffix(path, ".go") || strings.HasSuffix(path, "_test.go") {
			return err
		}
		src, err := os.ReadFile(path)
		if err != nil {
			return err
		}
		for i, line := range strings.Split(string(src), "\n") {
			for _, q := range quoted {
				if strings.Contains(line, q) && !calendarAllowed(line) {
					t.Errorf("%s:%d names %s, which the shutdown calendar lists (mark a deliberate use with %q and a reason)", path, i+1, q, calendarAllowMarker)
				}
			}
		}
		return nil
	})
	if err != nil {
		t.Fatal(err)
	}

	for line, want := range map[string]bool{
		`	"dall-e-3": "gpt-image-2", // calendar:allow retired id mapped to its replacement`: true,
		`	"dall-e-3": "gpt-image-2", // calendar:allow`:                                      false,
		`	defaultImageModel = "dall-e-3"`:                                                    false,
	} {
		if got := calendarAllowed(line); got != want {
			t.Errorf("calendarAllowed(%q) = %v, want %v", line, got, want)
		}
	}
}

// calendarAllowMarker, followed by a reason on the same line, exempts that
// line of non-test code from TestOpenAIImageDefaultNotDeprecated.
const calendarAllowMarker = "// calendar:allow"

// calendarAllowed reports whether line carries calendarAllowMarker with a
// reason after it.
func calendarAllowed(line string) bool {
	_, reason, ok := strings.Cut(line, calendarAllowMarker)
	return ok && strings.TrimSpace(reason) != ""
}

// Every date the vendored litellm data also carries for a calendar entry
// agrees with it, and no replacement is itself shut down by the day the
// model it replaces goes.
func TestDeprecationsAgreeWithLiteLLM(t *testing.T) {
	cal := loadCalendar(t)
	var rows map[string]struct {
		DeprecationDate string `json:"deprecation_date"`
	}
	if err := json.Unmarshal(liteLLMData, &rows); err != nil {
		t.Fatal(err)
	}
	checked := 0
	for key, d := range cal.byKey {
		// litellm names OpenAI's models without a host.
		if row, ok := rows[strings.TrimPrefix(strings.TrimPrefix(key, OpenAIAPI+"/"), OpenRouterAPI+"/")]; ok && row.DeprecationDate != "" {
			checked++
			if row.DeprecationDate != d.ShutdownDate {
				t.Errorf("%s: calendar %s, litellm %s", key, d.ShutdownDate, row.DeprecationDate)
			}
		}
		host, _, _ := strings.Cut(key, "/")
		if !strings.Contains(key, "/") {
			host = ""
		}
		for _, name := range strings.Split(d.Replacement, " or ") {
			if r, gone := cal.Ended(host, name, d.shutdown); gone {
				t.Errorf("%s is replaced by %s, which is itself shut down: %s", key, name, r.Reason())
			}
		}
	}
	if checked < cal.Len()/2 {
		t.Errorf("only %d of %d calendar entries were checked against litellm", checked, cal.Len())
	}
}

func TestParseDeprecationsRefusesBadEntries(t *testing.T) {
	for name, body := range map[string]string{
		"not json":       `{`,
		"bad date":       `{"models":{"m":{"shutdown_date":"23/10/2026","replacement":"n"}}}`,
		"no date":        `{"models":{"m":{"replacement":"n"}}}`,
		"no replacement": `{"models":{"m":{"shutdown_date":"2026-10-23"}}}`,
		"no model id":    `{"models":{"azure/":{"shutdown_date":"2026-10-23","replacement":"n"}}}`,
		"vendor: none":   `{"vendor_refuses":{"h":{"source":"s","models":{"m":{"shutdown_date":"2026-10-23"}}}}}`,
		"listed twice":   `{"models":{"h/m":{"shutdown_date":"2026-10-23","replacement":"n"}},"vendor_refuses":{"h":{"source":"s","models":{"m":{"shutdown_date":"2026-10-23","replacement":"n"}}}}}`,
	} {
		if _, err := ParseDeprecations([]byte(body)); err == nil {
			t.Errorf("%s: parsed, want an error", name)
		}
	}
}

// A page gives the days of its own host. No entry holds at another one: Azure, and every
// other address whose type is "openai" (OpenRouter, a proxy, an own base URL). Two of
// Google's are left that hold everywhere.
func TestADayHoldsAtTheHostThatGivesIt(t *testing.T) {
	cal := loadCalendar(t)
	pages := map[string]string{
		"https://platform.openai.com/docs/deprecations":                                  OpenAIAPI,
		"https://developers.openai.com/api/docs/deprecations":                            OpenAIAPI,
		"https://openrouter.ai/models":                                                   OpenRouterAPI,
		"https://learn.microsoft.com/azure/ai-foundry/openai/concepts/model-retirements": "azure",
		"https://learn.microsoft.com/azure/foundry/concepts/model-lifecycle-retirement":  "azure",
		"https://ai.google.dev/gemini-api/docs/deprecations":                             "gemini",
	}
	for key, d := range cal.byKey {
		host, model, ok := strings.Cut(key, "/")
		if key == "gemini-2.5-flash-image" || key == "imagen-3.0-generate-002" {
			continue
		}
		if !ok || pages[d.Source] != host {
			t.Errorf("%s: its day is from %s", key, d.Source)
			continue
		}
		for _, name := range []string{model, "openai/" + model} {
			if got, ended := cal.Ended(host, name, d.shutdown); !ended || got != d {
				t.Errorf("Ended(%s, %s, %s) = (%+v, %t), want the entry", host, name, d.ShutdownDate, got, ended)
			}
			if _, ended := cal.Ended(host, name, d.shutdown.Add(-time.Nanosecond)); ended {
				t.Errorf("%s has ended before %s", key, d.ShutdownDate)
			}
			if _, gone := cal.ShutDown(host, name, d.shutdown); gone == d.VendorRefuses {
				t.Errorf("%s: refused by the gateway %t, by the vendor %t", key, gone, d.VendorRefuses)
			}
		}
		for _, other := range []string{"openai", OpenAIAPI, OpenRouterAPI, "azure", "gemini", "vertex", "anthropic", ""} {
			if got, ended := cal.Ended(other, model, d.shutdown); ended && got == d && other != host {
				t.Errorf("%s has ended at %q too", key, other)
			}
		}
	}
}

// The gateway leaves the refusal to OpenAI for every model that its page of December
// 2026 adds. Ten rows as they stand there.
func TestDaysOfOpenAIsPage(t *testing.T) {
	cal := loadCalendar(t)
	for _, tc := range []struct{ model, date, replacement string }{
		{"gpt-4o-realtime-preview-2024-10-01", "2025-10-10", "gpt-realtime-1.5"},
		{"o1-mini", "2025-10-27", "o4-mini"},
		{"gpt-4-0314", "2026-03-26", "gpt-5 or gpt-4.1"}, // not the earliest day the page estimated first
		{"gpt-4-turbo-preview", "2026-03-26", "gpt-5 or gpt-4.1"},
		{"computer-use-preview", "2026-07-23", "gpt-5.6-terra"},
		{"babbage-002", "2026-09-28", "gpt-5.6-terra"}, // not the day its fine-tuning ended
		{"gpt-4-turbo", "2026-10-23", "gpt-5.6-sol"},
		{"o1-pro", "2026-10-23", "gpt-5.6-sol"},
		{"gpt-4o", "2027-01-14", "gpt-6-luna"},
		{"whisper-1", "2027-02-26", "gpt-live-transcribe or gpt-transcribe"},
	} {
		d, ok := cal.Lookup(OpenAIAPI, tc.model)
		if !ok || d.ShutdownDate != tc.date || d.Replacement != tc.replacement || !d.VendorRefuses {
			t.Errorf("%s on OpenAI's own API: %+v (listed %t), want %s -> %s, refused by OpenAI", tc.model, d, ok, tc.date, tc.replacement)
		}
	}
	d, _ := cal.Lookup(OpenAIAPI, "gpt-4-turbo")
	if want := "model gpt-4-turbo was shut down on 2026-10-23; use gpt-5.6-sol instead"; d.Reason() != want {
		t.Errorf("reason %q, want %q", d.Reason(), want)
	}
}

func TestShutdownOpenAIRetiredTextModels(t *testing.T) {
	cal := loadCalendar(t)
	after := day("2026-12-16T00:00:00Z")
	before := day("2026-12-10T23:59:59Z")

	for _, tc := range []struct{ model, replacement string }{
		{"gpt-5", "gpt-6.2-sol"},
		{"gpt-5-2025-08-07", "gpt-6.2-sol"},
		{"gpt-5-mini", "gpt-6.1-terra"},
		{"gpt-5-mini-2025-08-07", "gpt-6.1-terra"},
		{"gpt-5-nano", "gpt-6-luna"},
		{"gpt-5-nano-2025-08-07", "gpt-6-luna"},
		{"gpt-5-pro", "gpt-6.2-sol"},
		{"o3", "gpt-6.2-sol"},
		{"o3-2025-04-16", "gpt-6.2-sol"},
		{"o3-pro", "gpt-6.2-sol"},
	} {
		if _, ended := cal.Ended(OpenAIAPI, tc.model, before); ended {
			t.Errorf("%s ended on %s, before 2026-12-11", tc.model, before.Format(time.DateOnly))
		}
		d, ended := cal.Ended(OpenAIAPI, tc.model, after)
		if !ended || d.ShutdownDate != "2026-12-11" || d.Replacement != tc.replacement {
			t.Errorf("Ended(api.openai.com, %s, %s) = (%+v, %t), want 2026-12-11 -> %s", tc.model, after.Format(time.DateOnly), d, ended, tc.replacement)
		}
		// OpenAI refuses the call itself, so a fallback on its 404 still runs.
		if _, refused := cal.ShutDown(OpenAIAPI, tc.model, after); refused {
			t.Errorf("%s is refused before OpenAI is asked", tc.model)
		}
	}

	// Azure retains gpt-5 text models into 2027; OpenAI shutdown dates must not refuse Azure routes today.
	for _, tc := range []struct{ model, shutdownDate, replacement string }{
		{"gpt-5", "2027-02-09", "gpt-6.2-sol"},
		{"gpt-5-2025-08-07", "2027-02-09", "gpt-6.2-sol"},
		{"gpt-5-mini", "2027-07-13", "gpt-6.1-terra"},
		{"gpt-5-mini-2025-08-07", "2027-07-13", "gpt-6.1-terra"},
		{"gpt-5-nano", "2027-02-09", "gpt-6-luna"},
		{"gpt-5-nano-2025-08-07", "2027-02-09", "gpt-6-luna"},
		{"gpt-5-pro", "2027-04-07", "gpt-6.2-sol"},
	} {
		if d, ended := cal.Ended("azure", tc.model, after); ended {
			t.Errorf("azure %s has ended on %s: %+v", tc.model, after.Format(time.DateOnly), d)
		}
		shutdown := day(tc.shutdownDate + "T00:00:00Z")
		d, ended := cal.Ended("azure", tc.model, shutdown)
		if !ended || d.ShutdownDate != tc.shutdownDate || d.Replacement != tc.replacement {
			t.Errorf("Ended(azure, %s, %s) = (%+v, %t), want %s -> %s", tc.model, tc.shutdownDate, d, ended, tc.shutdownDate, tc.replacement)
		}
		if _, refused := cal.ShutDown("azure", tc.model, shutdown); refused {
			t.Errorf("%s is refused before Azure is asked", tc.model)
		}
	}

	// Non-OpenRouter hosts must not refuse glm-4.5 based on reseller listing expiry.
	if d, gone := cal.ShutDown("openai", "glm-4.5", day("2027-01-02T00:00:00Z")); gone {
		t.Errorf("glm-4.5 unexpectedly refused on direct host: %+v", d)
	}

	for _, current := range []string{"gpt-6.2-sol", "gpt-6.1-terra", "gpt-6-luna", "gpt-5.4", "gpt-5.4-mini"} {
		if d, gone := cal.ShutDown("openai", current, after); gone {
			t.Errorf("%s unexpectedly refused: %+v", current, d)
		}
	}
}

// OpenAI shut these text models down on 2026-12-11. The calendar says so for
// OpenAI's own API alone, where OpenAI refuses the call: a provider of type
// "openai" may as well be a reseller or a customer's proxy that still serves
// them, and a refusal would come before the caller's fallback models. An entry
// without a host holds everywhere, so no text model may have one.
func TestNoTextModelIsRefusedOnOpenAIsDate(t *testing.T) {
	cal := loadCalendar(t)
	now := day("2026-12-31T00:00:00Z")
	for _, model := range []string{
		"gpt-5", "gpt-5-2025-08-07", "gpt-5-mini", "gpt-5-mini-2025-08-07", "gpt-5-nano", "gpt-5-nano-2025-08-07",
		"gpt-5-pro", "gpt-5-pro-2025-10-06", "o3", "o3-2025-04-16", "o3-pro", "o3-pro-2025-06-10", "codestral-2508",
	} {
		for _, host := range []string{"openai", "azure", "anthropic", "openrouter", "vercel", ""} {
			for _, name := range []string{model, "openai/" + model} {
				if d, gone := cal.ShutDown(host, name, now); gone {
					t.Errorf("%s refused on host %q: %s", name, host, d.Reason())
				}
			}
		}
	}
	for key := range cal.byKey {
		if !strings.Contains(key, "/") && !strings.Contains(key, "image") && !strings.HasPrefix(key, "dall-e") {
			t.Errorf("%s is a text model entered without the host that retires it", key)
		}
	}
}
