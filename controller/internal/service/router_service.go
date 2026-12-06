/*
Copyright 2024.

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/

package service

import (
	"context"
	"net"
	"os"
	"sync"
	"time"

	"github.com/golang-jwt/jwt/v5"
	"github.com/grpc-ecosystem/go-grpc-middleware/v2/interceptors/recovery"
	"github.com/jumpstarter-dev/jumpstarter/controller/internal/authentication"
	jlog "github.com/jumpstarter-dev/jumpstarter/controller/internal/log"
	pb "github.com/jumpstarter-dev/jumpstarter/controller/internal/protocol/jumpstarter/v1"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/reflection"
	"google.golang.org/grpc/status"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/log"
)

// RouterService exposes a gRPC service
type RouterService struct {
	pb.UnimplementedRouterServiceServer
	ServerOptions []grpc.ServerOption
	pending       sync.Map
}

type streamContext struct {
	done   chan struct{}
	stream pb.RouterService_StreamServer
}

// authenticate returns the stream name and the time the token expires.
func (s *RouterService) authenticate(ctx context.Context) (string, time.Time, error) {
	token, err := authentication.BearerTokenFromContext(ctx)
	if err != nil {
		// Wrap any BearerTokenFromContext error as Unauthenticated.
		// The underlying function may return InvalidArgument for missing
		// metadata or malformed headers, but from the router's perspective
		// any failure to extract a bearer token is an authentication failure.
		return "", time.Time{}, status.Errorf(codes.Unauthenticated, "missing or invalid authorization: %v", err)
	}

	var claims jwt.RegisteredClaims
	parsed, err := jwt.ParseWithClaims(
		token,
		&claims,
		func(t *jwt.Token) (any, error) { return []byte(os.Getenv("ROUTER_KEY")), nil },
		jwt.WithIssuer("https://jumpstarter.dev/stream"),
		jwt.WithAudience("https://jumpstarter.dev/router"),
		jwt.WithIssuedAt(),
		jwt.WithExpirationRequired(),
		jwt.WithValidMethods([]string{
			jwt.SigningMethodHS256.Name,
			jwt.SigningMethodHS384.Name,
			jwt.SigningMethodHS512.Name,
		}),
	)

	if err != nil || !parsed.Valid {
		return "", time.Time{}, status.Errorf(codes.Unauthenticated, "invalid jwt token")
	}

	// WithExpirationRequired rejected tokens without an expiry.
	return claims.Subject, claims.ExpiresAt.Time, nil
}

func (s *RouterService) Stream(stream pb.RouterService_StreamServer) error {
	ctx := jlog.LogContext(stream.Context())
	logger := log.FromContext(ctx)

	streamName, expiresAt, err := s.authenticate(ctx)
	if err != nil {
		logger.Info("router authentication failed", "error", err.Error())
		return err
	}

	logger.Info("streaming", "stream", streamName)

	sctx := &streamContext{
		done:   make(chan struct{}),
		stream: stream,
	}

	actual, loaded := s.pending.LoadOrStore(streamName, sctx)
	if loaded {
		// peer connected - clean up
		first := actual.(*streamContext)
		// Removing the waiting peer from pending is what claims it. The waiting
		// peer removes itself the same way when it leaves or its token expires,
		// and only one of the two CompareAndDelete calls can succeed. Losing
		// means the only other peer for this token is gone, so fail now.
		if !s.pending.CompareAndDelete(streamName, first) {
			logger.Info("the other side left before the stream was paired", "stream", streamName)
			return status.Error(codes.Aborted, "the other side left before the stream was paired")
		}
		defer close(first.done)
		logger.Info("forwarding", "stream", streamName)
		err = Forward(stream, first.stream)
		logger.Info("forwarding ended", "stream", streamName, "error", err)
		return err
	}

	// First peer - wait for second peer before cleaning up
	defer s.pending.CompareAndDelete(streamName, sctx)
	logger.Info("waiting for the other side", "stream", streamName)
	// Once the token expires no other peer can authenticate for this
	// stream, so waiting longer would hold this peer open forever.
	expiry := time.NewTimer(time.Until(expiresAt))
	defer expiry.Stop()
	select {
	case <-sctx.done:
		return nil
	case <-ctx.Done():
		if s.pending.CompareAndDelete(streamName, sctx) {
			return nil
		}
	case <-expiry.C:
		if s.pending.CompareAndDelete(streamName, sctx) {
			logger.Info("stream expired before the other side connected", "stream", streamName)
			return status.Error(codes.DeadlineExceeded, "router token expired before the other side connected")
		}
	}
	// A second peer claimed this stream before we could remove it. Wait for
	// Forward to return so first.stream stays valid for its full duration.
	<-sctx.done
	return nil
}

func (s *RouterService) Start(ctx context.Context) error {
	log := log.FromContext(ctx)

	dnsnames, ipaddresses, err := endpointToSAN(routerEndpoint())
	if err != nil {
		return err
	}

	tlsCreds, _, err := LoadTLSCredentials("jumpstarter router", dnsnames, ipaddresses)
	if err != nil {
		return err
	}

	opts := []grpc.ServerOption{
		grpc.Creds(tlsCreds),
		grpc.ChainUnaryInterceptor(recovery.UnaryServerInterceptor()),
		grpc.ChainStreamInterceptor(recovery.StreamServerInterceptor()),
	}
	opts = append(opts, s.ServerOptions...)
	server := grpc.NewServer(opts...)

	pb.RegisterRouterServiceServer(server, s)

	reflection.Register(server)
	listener, err := net.Listen("tcp", ":8083")
	if err != nil {
		return err
	}

	log.Info("Starting grpc router service on port 8083")
	go func() {
		<-ctx.Done()
		log.Info("Stopping grpc router service")
		server.Stop()
	}()

	return server.Serve(listener)
}

// SetupWithManager sets up the controller with the Manager.
func (s *RouterService) SetupWithManager(mgr ctrl.Manager) error {
	return mgr.Add(s)
}
