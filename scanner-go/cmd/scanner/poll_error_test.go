package main

import (
	"context"
	"errors"
	"fmt"
	"testing"
)

type testHTTPStatusError struct{ code int }

func (e testHTTPStatusError) Error() string { return fmt.Sprintf("HTTP %d", e.code) }
func (e testHTTPStatusError) StatusCode() int { return e.code }

func TestClassifyPollFetchError(t *testing.T) {
	tests := []struct {
		name string
		err error
		success bool
		want string
	}{
		{name: "success", success: true, want: ""},
		{name: "empty response", want: "empty_response"},
		{name: "deadline", err: context.DeadlineExceeded, want: "context_deadline"},
		{name: "wrapped cancellation", err: fmt.Errorf("wrapped: %w", context.Canceled), want: "context_canceled"},
		{name: "rate limited", err: testHTTPStatusError{429}, want: "http_status_429"},
		{name: "server error", err: testHTTPStatusError{503}, want: "http_status_503"},
		{name: "other", err: errors.New("request failed"), want: "other"},
	}
	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			if got := classifyPollFetchError(tt.err, tt.success); got != tt.want {
				t.Fatalf("classifyPollFetchError() = %q, want %q", got, tt.want)
			}
		})
	}
}
