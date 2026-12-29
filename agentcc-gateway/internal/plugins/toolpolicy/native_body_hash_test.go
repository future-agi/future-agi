package toolpolicy

import (
	"bytes"
	"context"
	"encoding/json"
	"runtime"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/toolview"
)

// carrier is a native request of another type than toolview.NativeRequest: only its
// body tells that it changed.
type carrier struct {
	*toolview.NativeRequest
	body []byte
}

func (c *carrier) Body() []byte { return bytes.Clone(c.body) }

func nativeContext(t *testing.T, view models.NativeBody) *models.RequestContext {
	t.Helper()
	rc := models.AcquireRequestContext()
	t.Cleanup(rc.Release)
	rc.Request = nil
	rc.PassThrough = view
	return rc
}

func TestPreparedNativeBodyCannotChange(t *testing.T) {
	const body = `{"messages":[{"role":"user","content":"before"}],"tools":[{"name":"one","input_schema":{}},{"name":"two","input_schema":{}}]}`
	ctx := context.Background()
	for _, tc := range []struct {
		name string
		make func() (models.NativeBody, func(t *testing.T))
	}{
		{"a check rewrites a text", func() (models.NativeBody, func(*testing.T)) {
			view := toolview.Anthropic([]byte(body))
			return view, func(t *testing.T) {
				chat, why := view.ChatRequest(ctx)
				if why != "" {
					t.Fatal(why)
				}
				chat.Messages[0].Content = json.RawMessage(`"behind"`)
				if err := view.ApplyChecks(); err != nil {
					t.Fatal(err)
				}
			}
		}},
		{"a filter removes a tool", func() (models.NativeBody, func(*testing.T)) {
			view := toolview.Anthropic([]byte(body))
			return view, func(t *testing.T) {
				tools, err := view.ToolSnapshot(ctx)
				if err != nil {
					t.Fatal(err)
				}
				first, _ := tools.Tool(0)
				if err := view.ApplyToolFilter(ctx, tools, []toolview.ToolID{first.ID()}); err != nil {
					t.Fatal(err)
				}
			}
		}},
		{"another carrier with a body of the same length", func() (models.NativeBody, func(*testing.T)) {
			view := &carrier{toolview.Anthropic([]byte(body)), []byte(body)}
			return view, func(*testing.T) { view.body = bytes.Replace(view.body, []byte("before"), []byte("behind"), 1) }
		}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p := New(config.ToolPolicyConfig{Enabled: true, Deny: []string{"three"}}, nil)
			view, change := tc.make()
			rc := nativeContext(t, view)
			for range 2 {
				if err := p.PrepareNative(ctx, rc); err != nil {
					t.Fatalf("the same body is refused: %v", err)
				}
			}
			before := view.Body()
			change(t)
			if bytes.Equal(before, view.Body()) {
				t.Fatal("the body did not change")
			}
			if err := p.PrepareNative(ctx, rc); err == nil {
				t.Fatal("a changed body passed on the old decision")
			}
			if result := p.ProcessRequest(ctx, rc); result.Error == nil {
				t.Fatal("a changed body passed the second run")
			}
		})
	}
}

// The policy keeps what it needs for its second run until the call ends. That is not
// the body.
func TestPreparedNativeBodyIsNotKept(t *testing.T) {
	const size = 8 << 20
	body := []byte(`{"messages":[{"role":"user","content":"` + string(bytes.Repeat([]byte("a"), size)) + `"}],"tools":[{"name":"one","input_schema":{}}]}`)
	for name, cfg := range map[string]config.ToolPolicyConfig{
		"no policy": {},
		"policy":    {Enabled: true, Deny: []string{"two"}},
	} {
		t.Run(name, func(t *testing.T) {
			p := New(cfg, nil)
			rc := nativeContext(t, toolview.Anthropic(body))
			before := heap()
			if err := p.PrepareNative(context.Background(), rc); err != nil {
				t.Fatal(err)
			}
			if kept := heap() - before; kept > size/4 {
				t.Errorf("keeps %.2f bytes for each byte of the body", float64(kept)/size)
			}
			runtime.KeepAlive(rc)
		})
	}
}

func heap() int64 {
	var m runtime.MemStats
	runtime.GC()
	runtime.GC()
	runtime.ReadMemStats(&m)
	return int64(m.HeapAlloc)
}
