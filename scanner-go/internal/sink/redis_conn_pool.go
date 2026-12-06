package sink

import (
	"bufio"
	"crypto/tls"
	"context"
	"errors"
	"fmt"
	"io"
	"net"
	"strconv"
	"strings"
	"time"
)

// Redis RESP connection pool. Companion of redis_pub.go to keep
// that file within the 500-line quality limit.

type RESPClientOptions struct {
	Addr       string
	Timeout    time.Duration
	Username   string
	Password   string
	TLSEnabled bool
	ServerName string
	PoolSize   int
}

type RESPClient struct {
	addr      string
	timeout   time.Duration
	username  string
	password  string
	tlsConfig *tls.Config
	pool      chan *respConn
}

// respConn is a reusable, pre-authenticated Redis connection.
type respConn struct {
	conn   net.Conn
	reader *bufio.Reader
}

const defaultRESPPoolSize = 32

func NewRESPClient(addr string, timeout time.Duration) *RESPClient {
	return NewRESPClientWithOptions(RESPClientOptions{Addr: addr, Timeout: timeout})
}

func NewRESPClientWithOptions(options RESPClientOptions) *RESPClient {
	if options.Timeout <= 0 { options.Timeout = 3 * time.Second }
	if options.PoolSize <= 0 { options.PoolSize = defaultRESPPoolSize }
	client := &RESPClient{
		addr: options.Addr, timeout: options.Timeout,
		username: options.Username, password: options.Password,
		pool: make(chan *respConn, options.PoolSize),
	}
	if options.TLSEnabled {
		serverName := strings.TrimSpace(options.ServerName)
		if serverName == "" {
			host, _, err := net.SplitHostPort(options.Addr)
			if err == nil { serverName = host } else { serverName = options.Addr }
		}
		client.tlsConfig = &tls.Config{MinVersion: tls.VersionTLS12, ServerName: serverName}
	}
	return client
}

func encodeRESPCommand(args ...string) string {
	var sb strings.Builder
	sb.WriteString(fmt.Sprintf("*%d\r\n", len(args)))
	for _, arg := range args { sb.WriteString(fmt.Sprintf("$%d\r\n%s\r\n", len(arg), arg)) }
	return sb.String()
}

func readRESPResponse(reader *bufio.Reader) (string, int64, bool, error) {
	line, err := reader.ReadString('\n')
	if err != nil { return "", 0, false, err }
	line = strings.TrimSuffix(strings.TrimSuffix(line, "\n"), "\r")
	if len(line) == 0 { return "", 0, false, errors.New("empty RESP response") }
	switch line[0] {
	case '+': return line[1:], 0, false, nil
	case '-': return "", 0, false, errors.New(line[1:])
	case ':':
		n, err := strconv.ParseInt(line[1:], 10, 64)
		return "", n, false, err
	case '$':
		size, err := strconv.Atoi(line[1:])
		if err != nil { return "", 0, false, err }
		if size < 0 { return "", 0, true, nil }
		buf := make([]byte, size+2)
		if _, err := io.ReadFull(reader, buf); err != nil { return "", 0, false, err }
		return string(buf[:size]), 0, false, nil
	default: return "", 0, false, fmt.Errorf("unexpected RESP prefix: %q", line)
	}
}

func (c *RESPClient) execCommand(ctx context.Context, args ...string) (string, int64, bool, error) {
	rc, err := c.acquireConn(ctx)
	if err != nil { return "", 0, false, err }
	result, execErr := c.execOnConn(ctx, rc, args)
	if execErr != nil {
		rc.conn.Close()
		// Retry once with a fresh connection: the pooled conn may be stale
		// after Redis restarts or idle disconnects.
		rc, err = c.acquireConn(ctx)
		if err != nil { return "", 0, false, err }
		result, execErr = c.execOnConn(ctx, rc, args)
		if execErr != nil {
			rc.conn.Close()
			return "", 0, false, execErr
		}
	}
	select {
	case c.pool <- rc:
	default:
		rc.conn.Close()
	}
	return result.str, result.intVal, result.isNil, nil
}

type respResult struct {
	str    string
	intVal int64
	isNil  bool
}

func (c *RESPClient) acquireConn(ctx context.Context) (*respConn, error) {
	select {
	case rc := <-c.pool:
		return rc, nil
	default:
	}
	return c.dialConn(ctx)
}

func (c *RESPClient) dialConn(ctx context.Context) (*respConn, error) {
	dialer := &net.Dialer{Timeout: c.timeout}
	var conn net.Conn
	var err error
	if c.tlsConfig != nil {
		tlsDialer := &tls.Dialer{NetDialer: dialer, Config: c.tlsConfig}
		conn, err = tlsDialer.DialContext(ctx, "tcp", c.addr)
	} else {
		conn, err = dialer.DialContext(ctx, "tcp", c.addr)
	}
	if err != nil { return nil, err }
	deadline := time.Now().Add(c.timeout)
	if ctxDeadline, ok := ctx.Deadline(); ok && ctxDeadline.Before(deadline) { deadline = ctxDeadline }
	if err := conn.SetDeadline(deadline); err != nil { conn.Close(); return nil, err }
	rc := &respConn{conn: conn, reader: bufio.NewReader(conn)}
	if c.password != "" {
		auth := []string{"AUTH", c.password}
		if c.username != "" { auth = []string{"AUTH", c.username, c.password} }
		if _, err := io.WriteString(conn, encodeRESPCommand(auth...)); err != nil {
			conn.Close()
			return nil, err
		}
		response, _, isNil, err := readRESPResponse(rc.reader)
		if err != nil { conn.Close(); return nil, fmt.Errorf("Redis AUTH failed: %w", err) }
		if isNil || response != "OK" {
			conn.Close()
			return nil, errors.New("Redis AUTH returned an unexpected response")
		}
	}
	return rc, nil
}

func (c *RESPClient) execOnConn(ctx context.Context, rc *respConn, args []string) (respResult, error) {
	deadline := time.Now().Add(c.timeout)
	if ctxDeadline, ok := ctx.Deadline(); ok && ctxDeadline.Before(deadline) { deadline = ctxDeadline }
	if err := rc.conn.SetDeadline(deadline); err != nil { return respResult{}, err }
	if _, err := io.WriteString(rc.conn, encodeRESPCommand(args...)); err != nil { return respResult{}, err }
	str, intVal, isNil, err := readRESPResponse(rc.reader)
	return respResult{str: str, intVal: intVal, isNil: isNil}, err
}
