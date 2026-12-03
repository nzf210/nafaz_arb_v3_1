package main

import (
	"context"
	"errors"
	"net"
	"strconv"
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
			return "http_status_" + strconv.Itoa(code)
		}
	}
	var statusProvider httpStatusCodeProvider
	if errors.As(err, &statusProvider) {
		code := statusProvider.HTTPStatusCode()
		if code >= 400 && code <= 599 {
			return "http_status_" + strconv.Itoa(code)
		}
	}
	var netErr net.Error
	if errors.As(err, &netErr) && netErr.Timeout() {
		return "network_timeout"
	}
	return "other"
}
