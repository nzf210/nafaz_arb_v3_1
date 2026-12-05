package okx

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"sort"
	"strconv"
	"strings"
	"time"

	"github.com/coder/websocket"
	"nafaz_arb/internal/adapter"
	"nafaz_arb/internal/domain"
)

type books5Frame struct {
	Event string `json:"event"`
	Code  string `json:"code"`
	Msg   string `json:"msg"`
	Arg   struct {
		Channel string `json:"channel"`
		InstID  string `json:"instId"`
	} `json:"arg"`
	Data []struct {
		Asks [][]string `json:"asks"`
		Bids [][]string `json:"bids"`
		Ts   string     `json:"ts"`
	} `json:"data"`
}

const (
	okxHeartbeatIdleTimeout = 20 * time.Second
	okxHeartbeatPongTimeout = 5 * time.Second
)

type okxTextHeartbeat struct {
	activity chan struct{}
	pongs    chan struct{}
	failure  chan error
	cancel   context.CancelFunc
}

type okxWebsocketMessage struct {
	raw []byte
	err error
}

func newOKXTextHeartbeat(ctx context.Context, conn *websocket.Conn, idleTimeout, pongTimeout time.Duration) *okxTextHeartbeat {
	heartbeatCtx, cancel := context.WithCancel(ctx)
	heartbeat := &okxTextHeartbeat{
		activity: make(chan struct{}, 1),
		pongs:    make(chan struct{}, 1),
		failure:  make(chan error, 1),
		cancel:   cancel,
	}
	go heartbeat.run(heartbeatCtx, conn, idleTimeout, pongTimeout)
	return heartbeat
}

func (h *okxTextHeartbeat) run(ctx context.Context, conn *websocket.Conn, idleTimeout, pongTimeout time.Duration) {
	for {
		idleTimer := time.NewTimer(idleTimeout)
		select {
		case <-ctx.Done():
			idleTimer.Stop()
			return
		case <-h.activity:
			idleTimer.Stop()
			continue
		case <-idleTimer.C:
		}

		select {
		case <-h.pongs:
		default:
		}
		pingCtx, cancelPing := context.WithTimeout(ctx, pongTimeout)
		writeErr := conn.Write(pingCtx, websocket.MessageText, []byte("ping"))
		cancelPing()
		if writeErr != nil {
			h.fail(fmt.Errorf("send OKX text ping: %w", writeErr))
			return
		}

		pongTimer := time.NewTimer(pongTimeout)
		pongReceived := false
		for !pongReceived {
			select {
			case <-ctx.Done():
				pongTimer.Stop()
				return
			case <-h.pongs:
				pongReceived = true
			case <-h.activity:
				// Market data may arrive while the heartbeat response is pending.
			case <-pongTimer.C:
				h.fail(fmt.Errorf("OKX text ping did not receive pong within %s", pongTimeout))
				return
			}
		}
		pongTimer.Stop()
	}
}

func (h *okxTextHeartbeat) messageReceived(isPong bool) {
	select {
	case h.activity <- struct{}{}:
	default:
	}
	if isPong {
		select {
		case h.pongs <- struct{}{}:
		default:
		}
	}
}

func (h *okxTextHeartbeat) fail(err error) {
	select {
	case h.failure <- err:
	default:
	}
}

func (h *okxTextHeartbeat) stop() {
	h.cancel()
}

func parseBooks5Snapshot(raw []byte, subscribed map[string]domain.MarketDescriptor, receivedAt time.Time) (domain.OrderBookSnapshot, bool, error) {
	var frame books5Frame
	if err := json.Unmarshal(raw, &frame); err != nil {
		if string(raw) == "pong" || string(raw) == "ping" {
			return domain.OrderBookSnapshot{}, false, nil
		}
		return domain.OrderBookSnapshot{}, false, fmt.Errorf("decode OKX books5 message: %w", err)
	}
	if frame.Event == "error" {
		return domain.OrderBookSnapshot{}, false, fmt.Errorf("OKX websocket error %s: %s", frame.Code, frame.Msg)
	}
	if frame.Event != "" || frame.Arg.Channel != "books5" || len(frame.Data) == 0 {
		return domain.OrderBookSnapshot{}, false, nil
	}
	desc, ok := subscribed[frame.Arg.InstID]
	if !ok {
		return domain.OrderBookSnapshot{}, false, nil
	}
	if receivedAt.IsZero() {
		return domain.OrderBookSnapshot{}, false, errors.New("books5 receive time is required")
	}
	exchangeTs, err := strconv.ParseInt(frame.Data[0].Ts, 10, 64)
	if err != nil || exchangeTs <= 0 {
		return domain.OrderBookSnapshot{}, false, fmt.Errorf("invalid OKX books5 timestamp %q", frame.Data[0].Ts)
	}
	multiplier := desc.ContractMultiplier
	if desc.MarketType == domain.MarketTypeSpot || multiplier <= 0 {
		multiplier = 1
	}
	bids, err := parseLevels(frame.Data[0].Bids, multiplier)
	if err != nil {
		return domain.OrderBookSnapshot{}, false, fmt.Errorf("parse OKX books5 bids: %w", err)
	}
	asks, err := parseLevels(frame.Data[0].Asks, multiplier)
	if err != nil {
		return domain.OrderBookSnapshot{}, false, fmt.Errorf("parse OKX books5 asks: %w", err)
	}
	if len(bids) == 0 || len(asks) == 0 {
		return domain.OrderBookSnapshot{}, false, errors.New("OKX books5 snapshot has an empty side")
	}
	return domain.OrderBookSnapshot{
		Exchange: desc.Exchange, CanonSymbol: desc.CanonSymbol, RawSymbol: desc.RawSymbol,
		MarketType: desc.MarketType, Bids: bids, Asks: asks,
		Volume24hUSDT: desc.Volume24hUSDT, TimestampMs: receivedAt.UnixMilli(),
		ExchangeTimestampMs: exchangeTs,
	}, true, nil
}

func (a *Adapter) StreamOrderBooks(ctx context.Context, markets []domain.MarketDescriptor) <-chan adapter.OrderBookStreamEvent {
	out := make(chan adapter.OrderBookStreamEvent, 128)
	go func() {
		defer close(out)
		subscribed := make(map[string]domain.MarketDescriptor, len(markets))
		for _, market := range markets {
			if market.Active && market.Exchange == a.Name() && market.RawSymbol != "" {
				subscribed[market.RawSymbol] = market
			}
		}
		if len(subscribed) == 0 {
			return
		}
		backoff := time.Second
		for ctx.Err() == nil {
			snapshotReceived := false
			err := a.streamBooks5Connection(ctx, subscribed, out, &snapshotReceived)
			if ctx.Err() != nil {
				return
			}
			if snapshotReceived {
				backoff = time.Second
			}
			if err != nil {
				select {
				case out <- adapter.OrderBookStreamEvent{Err: err}:
				case <-ctx.Done():
					return
				}
			}
			wait := backoff
			if wait > 30*time.Second {
				wait = 30 * time.Second
			}
			timer := time.NewTimer(wait)
			select {
			case <-ctx.Done():
				timer.Stop()
				return
			case <-timer.C:
			}
			if backoff < 30*time.Second {
				backoff *= 2
				if backoff > 30*time.Second {
					backoff = 30 * time.Second
				}
			}
		}
	}()
	return out
}

func (a *Adapter) streamBooks5Connection(ctx context.Context, subscribed map[string]domain.MarketDescriptor, out chan<- adapter.OrderBookStreamEvent, snapshotReceived *bool) error {
	endpoint := strings.TrimSpace(a.cfg.WSURL)
	if endpoint == "" {
		return errors.New("okx websocket url is required for orderbook streaming")
	}
	conn, _, err := websocket.Dial(ctx, endpoint, nil)
	if err != nil {
		return fmt.Errorf("connect OKX public websocket: %w", err)
	}
	defer conn.Close(websocket.StatusNormalClosure, "scanner reconnect")
	instIDs := make([]string, 0, len(subscribed))
	for instID := range subscribed {
		instIDs = append(instIDs, instID)
	}
	sort.Strings(instIDs)
	for start := 0; start < len(instIDs); start += 20 {
		end := start + 20
		if end > len(instIDs) {
			end = len(instIDs)
		}
		args := make([]map[string]string, 0, end-start)
		for _, instID := range instIDs[start:end] {
			args = append(args, map[string]string{"channel": "books5", "instId": instID})
		}
		request, err := json.Marshal(map[string]any{"op": "subscribe", "args": args})
		if err != nil {
			return err
		}
		writeCtx, cancelWrite := context.WithTimeout(ctx, 5*time.Second)
		err = conn.Write(writeCtx, websocket.MessageText, request)
		cancelWrite()
		if err != nil {
			return fmt.Errorf("subscribe OKX books5 batch %d: %w", start/20+1, err)
		}
		if end < len(instIDs) {
			timer := time.NewTimer(200 * time.Millisecond)
			select {
			case <-ctx.Done():
				timer.Stop()
				return ctx.Err()
			case <-timer.C:
			}
		}
	}

	heartbeat := newOKXTextHeartbeat(ctx, conn, okxHeartbeatIdleTimeout, okxHeartbeatPongTimeout)
	defer heartbeat.stop()
	readCtx, cancelRead := context.WithCancel(ctx)
	defer cancelRead()
	messages := make(chan okxWebsocketMessage, 1)
	go func() {
		defer close(messages)
		for {
			_, raw, readErr := conn.Read(readCtx)
			select {
			case <-readCtx.Done():
				return
			case messages <- okxWebsocketMessage{raw: raw, err: readErr}:
			}
			if readErr != nil {
				return
			}
		}
	}()

	for {
		select {
		case <-ctx.Done():
			return ctx.Err()
		case heartbeatErr := <-heartbeat.failure:
			return fmt.Errorf("OKX websocket heartbeat failed: %w", heartbeatErr)
		case message, ok := <-messages:
			if !ok {
				return errors.New("OKX websocket message reader stopped")
			}
			if message.err != nil {
				select {
				case heartbeatErr := <-heartbeat.failure:
					return fmt.Errorf("OKX websocket heartbeat failed: %w", heartbeatErr)
				default:
				}
				return fmt.Errorf("read OKX books5: %w", message.err)
			}
			raw := message.raw
			isPong := string(raw) == "pong"
			heartbeat.messageReceived(isPong)
			if isPong {
				continue
			}
			if string(raw) == "ping" {
				pongCtx, cancel := context.WithTimeout(ctx, 5*time.Second)
				writeErr := conn.Write(pongCtx, websocket.MessageText, []byte("pong"))
				cancel()
				if writeErr != nil {
					return fmt.Errorf("reply OKX websocket ping: %w", writeErr)
				}
				continue
			}
			book, ok, parseErr := parseBooks5Snapshot(raw, subscribed, time.Now())
			if parseErr != nil {
				return parseErr
			}
			if !ok {
				continue
			}
			*snapshotReceived = true
			select {
			case out <- adapter.OrderBookStreamEvent{Snapshot: &book}:
			case <-ctx.Done():
				return ctx.Err()
			}
		}
	}
}
