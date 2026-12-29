package middleware

import (
	"context"
	"net/http"
	"time"
)

type waitEndKey struct{}

// WaitForHalfOfTheTime lets a large body of a request to next wait for its room and for
// its turn until half of the time of the request is over. The other half is for the call
// itself. So a body that waited for its room waits for its turn only until that moment, or
// for the shortest time of that wait.
func WaitForHalfOfTheTime(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if deadline, ok := r.Context().Deadline(); ok {
			end := time.Now().Add(time.Until(deadline) / 2)
			r = r.WithContext(context.WithValue(r.Context(), waitEndKey{}, end))
		}
		next.ServeHTTP(w, r)
	})
}

// longestWait is how long a body of a request with ctx may wait from now on: until the
// end that WaitForHalfOfTheTime set, and never less than shortest.
func longestWait(ctx context.Context, shortest time.Duration) time.Duration {
	end, _ := ctx.Value(waitEndKey{}).(time.Time)
	return max(time.Until(end), shortest)
}
