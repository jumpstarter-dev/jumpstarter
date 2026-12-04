/*
Copyright 2026 The Jumpstarter Authors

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

package qemussh

import (
	"context"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/golang-jwt/jwt/v5"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/credentials/insecure"
	"google.golang.org/grpc/status"
	k8suuid "k8s.io/apimachinery/pkg/util/uuid"

	hpb "github.com/jumpstarter-dev/jumpstarter/controller/internal/protocol/jumpstarter/hostagent/v1"
	rpb "github.com/jumpstarter-dev/jumpstarter/controller/internal/protocol/jumpstarter/v1"
	"github.com/jumpstarter-dev/jumpstarter/controller/internal/service"
)

// interopController is a minimal controller that the real agent can Listen
// on: Dial pushes the stream to the agent's Listen and returns it.
type interopController struct {
	hpb.UnimplementedHostAgentServiceServer
	router string

	mu       sync.Mutex
	listener chan *hpb.ListenResponse
}

func (c *interopController) Listen(_ *hpb.ListenRequest, stream hpb.HostAgentService_ListenServer) error {
	ch := make(chan *hpb.ListenResponse, 8)
	c.mu.Lock()
	c.listener = ch
	c.mu.Unlock()
	for {
		select {
		case <-stream.Context().Done():
			return nil
		case msg := <-ch:
			if err := stream.Send(msg); err != nil {
				return err
			}
		}
	}
}

func (c *interopController) ReportStatus(context.Context, *hpb.ReportStatusRequest) (*hpb.ReportStatusResponse, error) {
	return &hpb.ReportStatusResponse{}, nil
}

func (c *interopController) Dial(context.Context, *hpb.DialRequest) (*hpb.DialResponse, error) {
	c.mu.Lock()
	ch := c.listener
	c.mu.Unlock()
	if ch == nil {
		return nil, status.Error(codes.Unavailable, "agent not listening")
	}
	now := time.Now()
	token, err := jwt.NewWithClaims(jwt.SigningMethodHS256, jwt.RegisteredClaims{
		Issuer:    "https://jumpstarter.dev/stream",
		Subject:   "interop-" + string(k8suuid.NewUUID()),
		Audience:  []string{"https://jumpstarter.dev/router"},
		ExpiresAt: jwt.NewNumericDate(now.Add(time.Minute)),
		IssuedAt:  jwt.NewNumericDate(now),
	}).SignedString([]byte(testAgentRouterKey))
	if err != nil {
		return nil, err
	}
	// The agent accepts plaintext only with an explicit http:// on loopback;
	// gRPC-Go wants a bare host:port. A real controller sends both sides the
	// same TLS endpoint.
	ch <- &hpb.ListenResponse{RouterEndpoint: "http://" + c.router, RouterToken: token}
	return &hpb.DialResponse{RouterEndpoint: c.router, RouterToken: token}, nil
}

// TestAgentHost_interopWithRealAgent drives the real `jumpstarter-exec
// connect` through the real router. Set JUMPSTARTER_EXEC_BIN to a binary
// built with `cargo build -p jumpstarter-exec --features connect`.
func TestAgentHost_interopWithRealAgent(t *testing.T) {
	bin := os.Getenv("JUMPSTARTER_EXEC_BIN")
	if bin == "" {
		t.Skip("set JUMPSTARTER_EXEC_BIN to a jumpstarter-exec built with --features connect")
	}
	t.Setenv("ROUTER_KEY", testAgentRouterKey)
	router := serveGRPC(t, func(s *grpc.Server) { rpb.RegisterRouterServiceServer(s, &service.RouterService{}) })
	ctl := &interopController{router: router}
	controller := serveGRPC(t, func(s *grpc.Server) { hpb.RegisterHostAgentServiceServer(s, ctl) })

	dir := t.TempDir()
	base := filepath.Join(dir, "base")
	token := filepath.Join(dir, "token")
	if err := os.WriteFile(token, []byte("agent-token"), 0o600); err != nil {
		t.Fatal(err)
	}
	agent := exec.Command(bin, "connect",
		"--endpoint", "http://"+controller,
		"--namespace", "lab", "--name", "mac-lab-07",
		"--token-file", token, "--base-dir", base,
		"--allow", "/bin/echo", "--allow", "/bin/sh")
	if err := agent.Start(); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = agent.Process.Kill(); _ = agent.Wait() })

	h, err := ConnectAgent(AgentConnectConfig{
		ControllerEndpoint: controller, Namespace: "lab", Name: "mac-lab-07", DialToken: "dial-token",
		dialOptions: []grpc.DialOption{grpc.WithTransportCredentials(insecure.NewCredentials())},
	})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = h.Close() })
	ctx := context.Background()

	// Wait for the agent to Listen.
	deadline := time.Now().Add(15 * time.Second)
	for {
		_, err := h.Exec(ctx, []string{"/bin/echo", "ready"})
		if err == nil {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("agent never served a session: %v", err)
		}
		time.Sleep(100 * time.Millisecond)
	}

	res, err := h.RunCommand(ctx, "echo out; echo err >&2; exit 3")
	if err != nil || res.Stdout != "out\n" || res.Stderr != "err\n" || res.ExitCode != 3 {
		t.Fatalf("RunCommand: %+v %v", res, err)
	}

	// The allowlist is enforced by the agent and surfaces as a policy error.
	if _, err := h.Exec(ctx, []string{"/usr/bin/id"}); !errors.Is(err, ErrHostPolicyDenied) {
		t.Fatalf("allowlist: %v", err)
	}

	canon, err := filepath.EvalSymlinks(base)
	if err != nil {
		t.Fatal(err)
	}
	cfg := filepath.Join(canon, "inst", "exporter.yaml")
	changed, _, err := h.ReconcileFile(ctx, cfg, "token: one\n")
	if err != nil || !changed {
		t.Fatalf("create: %v %v", changed, err)
	}
	if changed, _, err := h.ReconcileFile(ctx, cfg, "token: one\n"); err != nil || changed {
		t.Fatalf("idempotent reconcile: %v %v", changed, err)
	}
	if fi, err := os.Stat(cfg); err != nil || fi.Mode().Perm() != 0o600 {
		t.Fatalf("mode: %v %v", fi, err)
	}
	big := strings.Repeat("x", 3<<20)
	if _, _, err := h.ReconcileFile(ctx, filepath.Join(canon, "inst", "big"), big); err != nil {
		t.Fatal(err)
	}
	if got, _ := os.ReadFile(filepath.Join(canon, "inst", "big")); string(got) != big {
		t.Fatal("large file corrupted")
	}

	// Confinement is the agent's.
	if _, _, err := h.ReconcileFile(ctx, filepath.Join(dir, "outside"), "x"); !errors.Is(err, ErrHostPolicyDenied) {
		t.Fatalf("outside base dir: %v", err)
	}

	if err := h.MkdirAll(ctx, filepath.Join(canon, "inst", "tmp")); err != nil {
		t.Fatal(err)
	}
	if err := h.RemoveFile(ctx, cfg); err != nil {
		t.Fatal(err)
	}
	if err := h.RemoveAll(ctx, filepath.Join(canon, "inst")); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(filepath.Join(canon, "inst")); !os.IsNotExist(err) {
		t.Fatal("instance directory not removed")
	}
}
