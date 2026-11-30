package service

import (
	"context"
	"net"
	"testing"
	"time"

	"github.com/golang-jwt/jwt/v5"
	pb "github.com/jumpstarter-dev/jumpstarter/controller/internal/protocol/jumpstarter/v1"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/credentials/insecure"
	"google.golang.org/grpc/metadata"
	"google.golang.org/grpc/status"
	"google.golang.org/grpc/test/bufconn"
)

const testRouterKey = "test-router-key"

type routerPeer struct {
	conn   *grpc.ClientConn
	stream pb.RouterService_StreamClient
}

// routerToken signs a stream token. JWT times have whole-second precision,
// so pass an exp without a fraction to know exactly when the router sees it
// expire.
func routerToken(t *testing.T, subject string, exp time.Time) string {
	t.Helper()
	tok := jwt.NewWithClaims(jwt.SigningMethodHS256, jwt.RegisteredClaims{
		Issuer:    "https://jumpstarter.dev/stream",
		Audience:  jwt.ClaimStrings{"https://jumpstarter.dev/router"},
		Subject:   subject,
		IssuedAt:  jwt.NewNumericDate(time.Now()),
		ExpiresAt: jwt.NewNumericDate(exp),
	})
	signed, err := tok.SignedString([]byte(testRouterKey))
	if err != nil {
		t.Fatal(err)
	}
	return signed
}

// connectPeer gives each peer its own connection, so closing it drops the
// transport the way a killed process does.
func connectPeer(t *testing.T, lis *bufconn.Listener, token string) *routerPeer {
	t.Helper()
	conn, err := grpc.NewClient("passthrough:///bufnet",
		grpc.WithContextDialer(func(ctx context.Context, _ string) (net.Conn, error) {
			return lis.DialContext(ctx)
		}),
		grpc.WithTransportCredentials(insecure.NewCredentials()),
	)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = conn.Close() })
	// Bounds every blocking call on the stream if forwarding regresses. gRPC
	// sends the deadline to the router, so it must stay well above
	// requireStreamEnds' 3s, or a stuck survivor would end by deadline and pass.
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	t.Cleanup(cancel)
	ctx = metadata.AppendToOutgoingContext(ctx, "authorization", "Bearer "+token)
	stream, err := pb.NewRouterServiceClient(conn).Stream(ctx)
	if err != nil {
		t.Fatal(err)
	}
	return &routerPeer{conn: conn, stream: stream}
}

// connectFirstPeer starts a router and connects one peer to "stream-1",
// returning once the router has parked it to wait for the other side.
func connectFirstPeer(t *testing.T, token string) (*grpc.Server, *bufconn.Listener, *routerPeer) {
	t.Helper()
	t.Setenv("ROUTER_KEY", testRouterKey)
	lis := bufconn.Listen(bufconnSize)
	s := &RouterService{}
	gs := grpc.NewServer()
	pb.RegisterRouterServiceServer(gs, s)
	go func() { _ = gs.Serve(lis) }()
	t.Cleanup(gs.Stop)

	first := connectPeer(t, lis, token)
	deadline := time.Now().Add(5 * time.Second)
	for {
		if _, ok := s.pending.Load("stream-1"); ok {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("first peer never became pending")
		}
		time.Sleep(10 * time.Millisecond)
	}
	return gs, lis, first
}

// pairPeers starts a router and connects two peers to the same stream. The
// first is connected and parked before the second arrives, because the router
// treats them differently: the second one's handler runs the forwarding.
func pairPeers(t *testing.T, exp time.Time) (first, second *routerPeer) {
	t.Helper()
	token := routerToken(t, "stream-1", exp)
	_, lis, first := connectFirstPeer(t, token)
	second = connectPeer(t, lis, token)
	for _, dir := range [][2]*routerPeer{{first, second}, {second, first}} {
		if err := dir[0].stream.Send(&pb.StreamRequest{Payload: []byte("ping")}); err != nil {
			t.Fatal(err)
		}
		msg, err := dir[1].stream.Recv()
		if err != nil || string(msg.GetPayload()) != "ping" {
			t.Fatalf("forwarding not established: %v %v", msg, err)
		}
	}
	return first, second
}

// halfClose ends peer's sending side and gives the router time to read the
// EOF, so the next step happens on a stream the router already sees as
// half-closed.
func halfClose(t *testing.T, peer *routerPeer) {
	t.Helper()
	if err := peer.stream.CloseSend(); err != nil {
		t.Fatal(err)
	}
	time.Sleep(200 * time.Millisecond)
}

// requireStreamEnds fails unless the router ends peer's stream within 3s.
func requireStreamEnds(t *testing.T, peer *routerPeer) {
	t.Helper()
	done := make(chan error, 1)
	go func() {
		_, err := peer.stream.Recv()
		done <- err
	}()
	select {
	case err := <-done:
		if err == nil {
			t.Fatal("expected the stream to end, got a message")
		}
	case <-time.After(3 * time.Second):
		t.Fatal("router kept the stream open")
	}
}

// When one peer goes away without a clean close (killed, crashed, network
// lost), the router must end the other peer's stream, even when that peer is
// idle. Otherwise the survivor holds the session open until the lease ends.
func TestRouterEndsSurvivorWhenPeerDisconnects(t *testing.T) {
	for _, tc := range []struct {
		name           string
		killFirst      bool
		halfCloseFirst bool
	}{
		{name: "first peer killed", killFirst: true},
		{name: "second peer killed"},
		// No pipe reads from a half-closed peer any more, so only its stream
		// context shows it is gone.
		{name: "half-closed first peer killed", killFirst: true, halfCloseFirst: true},
		{name: "half-closed second peer killed", halfCloseFirst: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			first, second := pairPeers(t, time.Now().Add(time.Hour))
			dead, survivor := second, first
			if tc.killFirst {
				dead, survivor = first, second
			}
			if tc.halfCloseFirst {
				halfClose(t, dead)
			}
			_ = dead.conn.Close()
			requireStreamEnds(t, survivor)
		})
	}
}

// A half-close must leave the other direction open, and the stream ends once
// both sides have closed. The client and exporter rely on this TCP-style
// half-close to finish one direction while the other is still sending.
func TestRouterKeepsOtherDirectionAfterHalfClose(t *testing.T) {
	for _, tc := range []struct {
		name        string
		closerFirst bool
	}{
		{name: "first peer half-closes", closerFirst: true},
		{name: "second peer half-closes"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			first, second := pairPeers(t, time.Now().Add(time.Hour))
			closer, other := second, first
			if tc.closerFirst {
				closer, other = first, second
			}
			halfClose(t, closer)
			if err := other.stream.Send(&pb.StreamRequest{Payload: []byte("late")}); err != nil {
				t.Fatal(err)
			}
			msg, err := closer.stream.Recv()
			if err != nil || string(msg.GetPayload()) != "late" {
				t.Fatalf("data after half-close lost: %v %v", msg, err)
			}
			if err := other.stream.CloseSend(); err != nil {
				t.Fatal(err)
			}
			requireStreamEnds(t, closer)
			requireStreamEnds(t, other)
		})
	}
}

// Once a stream's token expires no other peer can authenticate for it, so a
// peer still waiting for the other side would wait forever: an exporter whose
// client never arrived keeps the tunnel open for the rest of its life. The
// router ends that peer's stream when the token expires.
func TestRouterEndsUnpairedPeerWhenTokenExpires(t *testing.T) {
	exp := time.Now().Add(3 * time.Second).Truncate(time.Second)
	_, _, first := connectFirstPeer(t, routerToken(t, "stream-1", exp))

	done := make(chan error, 1)
	go func() {
		_, err := first.stream.Recv()
		done <- err
	}()
	select {
	case err := <-done:
		// Allow a small slack for wall-clock adjustments between scheduling the
		// monotonic timer via time.Until(exp) and checking time.Now() here.
		const clockSkew = 50 * time.Millisecond
		if ended := time.Now(); ended.Before(exp.Add(-clockSkew)) {
			t.Fatalf("stream ended %v before the token expired: %v", exp.Sub(ended), err)
		}
		if status.Code(err) != codes.DeadlineExceeded {
			t.Fatalf("expected DeadlineExceeded, got %v", err)
		}
	case <-time.After(time.Until(exp) + 3*time.Second):
		t.Fatal("router kept the unpaired stream open after its token expired")
	}
}

// Expiry only bounds the wait for the other side. A pair formed in time must
// keep forwarding after the token expires, for as long as the session lasts.
func TestRouterKeepsPairedStreamPastTokenExpiry(t *testing.T) {
	exp := time.Now().Add(3 * time.Second).Truncate(time.Second)
	first, second := pairPeers(t, exp)
	time.Sleep(time.Until(exp) + 500*time.Millisecond)
	for _, dir := range [][2]*routerPeer{{first, second}, {second, first}} {
		if err := dir[0].stream.Send(&pb.StreamRequest{Payload: []byte("late")}); err != nil {
			t.Fatal(err)
		}
		msg, err := dir[1].stream.Recv()
		if err != nil || string(msg.GetPayload()) != "late" {
			t.Fatalf("forwarding stopped at token expiry: %v %v", msg, err)
		}
	}
}

// When a waiting peer disconnects before the other side arrives, its server
// handler must exit promptly rather than staying parked until token expiry.
func TestRouterReleasesUnpairedPeerOnDisconnect(t *testing.T) {
	gs, _, first := connectFirstPeer(t, routerToken(t, "stream-1", time.Now().Add(time.Hour)))
	_ = first.conn.Close()

	stopped := make(chan struct{})
	go func() {
		gs.GracefulStop()
		close(stopped)
	}()
	select {
	case <-stopped:
	case <-time.After(3 * time.Second):
		t.Fatal("router kept the waiting handler alive after the peer disconnected")
	}
}
