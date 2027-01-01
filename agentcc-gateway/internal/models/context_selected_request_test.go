package models

import (
	"slices"
	"sync"
	"testing"
)

// The first reader makes the view. What waits for it runs right after, once and in
// order, and can put another view in its place.
func TestSelectedGuardrailRequest_IsMadeByItsFirstReader(t *testing.T) {
	rc := AcquireRequestContext()
	defer rc.Release()
	made, copied := &ChatCompletionRequest{Model: "made"}, &ChatCompletionRequest{Model: "copied"}
	var ran []string
	rc.MakeSelectedGuardrailRequest(func() {
		ran = append(ran, "make")
		rc.SetSelectedGuardrailRequest(made)
	})
	rc.AfterSelectedGuardrailRequest(func() {
		ran = append(ran, "read "+rc.SelectedGuardrailRequest().Model)
	})
	rc.AfterSelectedGuardrailRequest(func() {
		ran = append(ran, "copy")
		rc.SetSelectedGuardrailRequest(copied)
	})
	if len(ran) != 0 {
		t.Fatalf("before the first read: %q", ran)
	}
	for range 2 {
		if got := rc.SelectedGuardrailRequest(); got != copied {
			t.Errorf("the view is %+v, want the copy", got)
		}
	}
	rc.AfterSelectedGuardrailRequest(func() { ran = append(ran, "at once") })
	if want := []string{"make", "read made", "copy", "at once"}; !slices.Equal(ran, want) {
		t.Errorf("ran %q, want %q", ran, want)
	}
}

// A request without a view says why, and is not read again.
func TestSelectedGuardrailRequest_WithoutAViewIsReadOnce(t *testing.T) {
	rc := AcquireRequestContext()
	defer rc.Release()
	runs := 0
	rc.MakeSelectedGuardrailRequest(func() {
		runs++
		rc.GuardrailInputUnsupported = "no text"
	})
	for range 2 {
		if got := rc.SelectedGuardrailRequest(); got != nil || rc.GuardrailInputUnsupported != "no text" {
			t.Errorf("the view is %+v, the reason %q", got, rc.GuardrailInputUnsupported)
		}
	}
	if runs != 1 {
		t.Errorf("made %d times, want once", runs)
	}
}

// Nothing is made once the request goes to the provider, or for the next request that
// gets the context.
func TestSelectedGuardrailRequest_IsNotMadeAfterItsEnd(t *testing.T) {
	for name, end := range map[string]func(*RequestContext){
		"sent": (*RequestContext).EndSelectedGuardrailRequest, "released": (*RequestContext).Release,
	} {
		t.Run(name, func(t *testing.T) {
			rc := AcquireRequestContext()
			rc.MakeSelectedGuardrailRequest(func() { t.Error("the view was made") })
			end(rc)
			if got := rc.SelectedGuardrailRequest(); got != nil {
				t.Errorf("the view is %+v", got)
			}
		})
	}
}

// Once the view is made, a call only reads it, so it may come from several goroutines.
func TestSelectedGuardrailRequest_IsOnlyReadOnceMade(t *testing.T) {
	rc := AcquireRequestContext()
	defer rc.Release()
	made := &ChatCompletionRequest{Model: "made"}
	rc.MakeSelectedGuardrailRequest(func() { rc.SetSelectedGuardrailRequest(made) })
	rc.SelectedGuardrailRequest()
	var readers sync.WaitGroup
	for range 2 {
		readers.Go(func() {
			if got := rc.SelectedGuardrailRequest(); got != made {
				t.Errorf("the view is %+v", got)
			}
		})
	}
	readers.Wait()
}
