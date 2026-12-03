package main

import (
	"context"
	"errors"
	"net"
)

type httpStatusCoder interface {
	StatusCode() int
}

type httpStatusCodeProvider interface {
	HTTPStatusCode() int
}

// classifyPollFetchError returns a low-cardinality reason suitable for cycle
// aggregates. It deliberately avoids logging raw error strings, which may
// contain request URLs or other sensitive request details.
func classifyPollFetchError(err error, success bool) string {
	if success {
		return ""
	}
	if err == nil {
		return "empty_response"
	}
	if errors.Is(err, context.DeadlineExceeded) {
		return "context_deadline"
	}
	if errors.Is(err, context.Canceled) {
		return "context_canceled"
	}

	var statusErr httpStatusCoder
	if errors.As(err, &statusErr) {
		code := statusErr.StatusCode()
		if code >= 400 && code <= 599 {
			return "http_status_" + itoa(code)
		}
	}
	var statusProvider httpStatusCodeProvider
	if errors.As(err, &statusProvider) {
		code := statusProvider.HTTPStatusCode()
		if code >= 400 && code <= 599 {
			return "http_status_" + itoa(code)
		}
	}
	var netErr net.Error
	if errors.As(err, &netErr) && netErr.Timeout() {
		return "network_timeout"
	}
	return "other"
}

func itoa(value int) string {
	if value == 429 {
		return "429"
	}
	if value == 408 {
		return "408"
	}
	if value == 500 {
		return "500"
	}
	if value == 502 {
		return "502"
	}
	if value == 503 {
		return "503"
	}
	if value == 504 {
		return "504"
	}
	// Status codes are bounded integers; avoid another dependency for formatting.
	if value < 10 {
		return "00" + string(rune('0'+value))
	}
	if value < 100 {
		return "0" + string(rune('0'+value/10)) + string(rune('0'+value%10))
	}
	return string(rune('0'+value/100)) + string(rune('0'+(value/10)%10)) + string(rune('0'+value%10))
}
