package ratelimit

import (
	"net/http"
	"strings"
	"testing"
	"time"
)

func TestRetryAfter(t *testing.T) {
	now := time.Date(2026, 1, 2, 3, 4, 5, 500000000, time.UTC)
	for _, tc := range []struct {
		value string
		want  int
	}{
		{"", 0}, {" \t", 0}, {" 17 ", 17}, {"0", 1}, {"0000000012", 12}, {"3600", 3600}, {"3601", 3600},
		{strings.Repeat("9", 100), 3600}, {strings.Repeat("9", 100) + "x", 0}, {"-1", 0}, {"+2", 0}, {"1.5", 0}, {"1, 2", 0},
		{now.Add(2 * time.Second).Format(http.TimeFormat), 2},
		{now.Add(-time.Hour).Format(http.TimeFormat), 1},
		{now.Add(2 * time.Hour).Format(http.TimeFormat), 3600},
		{now.Add(time.Minute).Format(time.RFC850), 60},
		{now.Add(time.Minute).Format(time.ANSIC), 60},
	} {
		t.Run(tc.value, func(t *testing.T) {
			if got := retryAfter(tc.value, now); got != tc.want {
				t.Errorf("retryAfter=%d want %d", got, tc.want)
			}
		})
	}
}
