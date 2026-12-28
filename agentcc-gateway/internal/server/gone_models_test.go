package server

import (
	"fmt"
	"net/http"
	"runtime"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

func goneSaying(text string) *models.APIError {
	return &models.APIError{Status: http.StatusNotFound, UpstreamStatus: http.StatusNotFound, ProviderStatus: http.StatusNotFound,
		Type: models.ErrTypeInvalidRequest, Code: "model_not_found", Message: text}
}

func goneAtFor(org, provider, address, key, model string) string {
	rc := &models.RequestContext{Metadata: map[string]string{"org_id": org}}
	return goneAt(rc, &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{
		provider: {Enabled: true, BaseURL: address, APIKey: key},
	}}, provider, model)
}

// What one provider says to one organization, at one address and for one key, is not said
// to another.
func TestAGoneModelIsGoneWhereItWasSaid(t *testing.T) {
	now := time.Now()
	var g goneModels
	g.note(goneAtFor("org-a", "openai", "https://api.openai.com", "key-1", "gpt-4-turbo"), now, goneSaying("The model does not exist"))
	for name, tc := range map[string]struct {
		at   string
		want bool
	}{
		"the same":             {goneAtFor("org-a", "openai", "https://api.openai.com", "key-1", "gpt-4-turbo"), true},
		"another organization": {goneAtFor("org-b", "openai", "https://api.openai.com", "key-1", "gpt-4-turbo"), false},
		"another provider":     {goneAtFor("org-a", "proxy", "https://api.openai.com", "key-1", "gpt-4-turbo"), false},
		"another address":      {goneAtFor("org-a", "openai", "https://us.api.openai.com", "key-1", "gpt-4-turbo"), false},
		"a new key":            {goneAtFor("org-a", "openai", "https://api.openai.com", "key-2", "gpt-4-turbo"), false},
		"another model":        {goneAtFor("org-a", "openai", "https://api.openai.com", "key-1", "gpt-4"), false},
	} {
		if got := g.get(tc.at, now) != nil; got != tc.want {
			t.Errorf("%s: gone = %v, want %v", name, got, tc.want)
		}
	}
	if at := goneAtFor("org-a", "openai", "", "key-1", strings.Repeat("m", 5000)); strings.Contains(at, "key-1") || len(at) > 100 {
		t.Errorf("the key of the memory has %d bytes: %q", len(at), at)
	}
}

func TestTheMemoryOfGoneModelsStaysSmall(t *testing.T) {
	now := time.Now()
	at := func(org, n int) string {
		return goneAtFor(fmt.Sprintf("org-%d", org), "openai", "", "key", fmt.Sprintf("gpt-4-%d", n))
	}
	var g goneModels
	kept := func(org, n int) bool { return g.get(at(org, n), now) != nil }

	// One organization has its own room, and takes none of another's.
	g.note(at(1, 0), now, goneSaying("gone"))
	for n := range maxGoneOfOne + 1 {
		g.note(at(2, n), now, goneSaying("gone"))
	}
	if !kept(1, 0) || !kept(2, 0) || !kept(2, maxGoneOfOne-1) || kept(2, maxGoneOfOne) {
		t.Errorf("one organization: %v %v %v %v", kept(1, 0), kept(2, 0), kept(2, maxGoneOfOne-1), kept(2, maxGoneOfOne))
	}

	// What is past its time goes, and makes room.
	now = now.Add(goneFor)
	g.note(at(2, maxGoneOfOne), now, goneSaying("gone"))
	if len(g.answer) != 1 || len(g.answer["org-2"]) != 1 || !kept(2, maxGoneOfOne) {
		t.Errorf("after its time: %d organizations, %d answers", len(g.answer), len(g.answer["org-2"]))
	}

	// All together have a limit too, and nobody loses an answer to a later one.
	for org := 3; len(g.answer)*maxGoneOfOne <= maxGoneModels; org++ {
		for n := range maxGoneOfOne {
			g.note(at(org, n), now, goneSaying("gone"))
		}
	}
	all := 0
	for _, answers := range g.answer {
		all += len(answers)
	}
	g.note(at(1, 0), now, goneSaying("gone"))
	if all != maxGoneModels || kept(1, 0) || !kept(2, maxGoneOfOne) || !kept(3, 0) {
		t.Errorf("all: %d answers, %v %v %v", all, kept(1, 0), kept(2, maxGoneOfOne), kept(3, 0))
	}
	g.note(at(2, maxGoneOfOne), now, nil) // it was served
	if kept(2, maxGoneOfOne) {
		t.Error("a model that was served is still called gone")
	}
}

func TestAGoneModelKeepsAShortAnswer(t *testing.T) {
	const long = 1 << 20
	heap := func() uint64 {
		var m runtime.MemStats
		runtime.GC()
		runtime.ReadMemStats(&m)
		return m.HeapAlloc
	}
	now, before := time.Now(), heap()
	var g goneModels
	at := func(n int) string { return goneAtFor("org", "openai", "", "key", fmt.Sprintf("gpt-4-%d", n)) }
	for n := range 64 {
		said := goneSaying("The model does not exist" + strings.Repeat("é", long/2))
		said.Type = strings.Repeat("t", long)
		g.note(at(n), now, said)
	}
	if after := heap(); after > before+16*long {
		t.Errorf("64 answers keep %d MiB", (after-before)>>20)
	}
	known := g.get(at(0), now)
	if known == nil || !routing.IsModelGone(known) || !routing.ShouldAutoFallback(known) || known.Status != http.StatusNotFound || len(known.Message) > 500 || !strings.HasPrefix(known.Message, "The model does not exist") {
		t.Errorf("the kept answer: %+v", known)
	}
}
