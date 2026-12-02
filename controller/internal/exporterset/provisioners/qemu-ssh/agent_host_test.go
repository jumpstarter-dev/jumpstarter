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
	"bufio"
	"bytes"
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"io"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/golang-jwt/jwt/v5"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/credentials/insecure"
	"google.golang.org/grpc/metadata"
	"google.golang.org/grpc/status"
	k8suuid "k8s.io/apimachinery/pkg/util/uuid"

	hpb "github.com/jumpstarter-dev/jumpstarter/controller/internal/protocol/jumpstarter/hostagent/v1"
	rpb "github.com/jumpstarter-dev/jumpstarter/controller/internal/protocol/jumpstarter/v1"
	"github.com/jumpstarter-dev/jumpstarter/controller/internal/service"
)

const testAgentRouterKey = "agent-host-test-router-key"

// fakeController plays the controller's HostAgentService: it checks the dial
// credential, signs a real router stream token, and hands the stream to the
// agent through sessions.
type fakeController struct {
	hpb.UnimplementedHostAgentServiceServer
	router   string
	sessions chan string
	// available is false to simulate a disconnected agent.
	available bool
}

func (f *fakeController) Dial(ctx context.Context, req *hpb.DialRequest) (*hpb.DialResponse, error) {
	md, _ := metadata.FromIncomingContext(ctx)
	if got := md.Get("authorization"); len(got) != 1 || got[0] != "Bearer dial-token" {
		return nil, status.Error(codes.Unauthenticated, "bad dial credential")
	}
	if got := md.Get("jumpstarter-kind"); len(got) != 1 || got[0] != "HostAgentDialer" {
		return nil, status.Error(codes.InvalidArgument, "kind")
	}
	if req.GetNamespace() != "lab" || req.GetName() != "mac-lab-07" {
		return nil, status.Error(codes.PermissionDenied, "wrong agent")
	}
	if !f.available {
		return nil, status.Error(codes.Unavailable, "host agent lab/mac-lab-07 is not connected")
	}
	now := time.Now()
	token, err := jwt.NewWithClaims(jwt.SigningMethodHS256, jwt.RegisteredClaims{
		Issuer: "https://jumpstarter.dev/stream",
		// Unique per stream, as the controller's UUIDs are: two sessions
		// sharing a subject would be paired with each other by the router.
		Subject:   "stream-" + string(k8suuid.NewUUID()),
		Audience:  []string{"https://jumpstarter.dev/router"},
		ExpiresAt: jwt.NewNumericDate(now.Add(time.Minute)),
		IssuedAt:  jwt.NewNumericDate(now),
	}).SignedString([]byte(testAgentRouterKey))
	if err != nil {
		return nil, err
	}
	f.sessions <- token
	return &hpb.DialResponse{RouterEndpoint: f.router, RouterToken: token}, nil
}

func serveGRPC(t *testing.T, register func(*grpc.Server)) string {
	t.Helper()
	lis, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	gs := grpc.NewServer()
	register(gs)
	go func() { _ = gs.Serve(lis) }()
	t.Cleanup(gs.Stop)
	return lis.Addr().String()
}

func dialInsecure(t *testing.T, addr string) *grpc.ClientConn {
	t.Helper()
	c, err := grpc.NewClient(addr, grpc.WithTransportCredentials(insecure.NewCredentials()))
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = c.Close() })
	return c
}

// fakeAgent is the host side: for each session it joins the router stream and
// serves one NDJSON request, as `jumpstarter-exec connect` does, against a
// directory standing in for the host's filesystem.
func fakeAgent(t *testing.T, router string, sessions <-chan string) {
	t.Helper()
	conn := dialInsecure(t, router)
	ctx, cancel := context.WithCancel(context.Background())
	t.Cleanup(cancel)
	go func() {
		for {
			select {
			case <-ctx.Done():
				return
			case token := <-sessions:
				go serveFakeSession(ctx, conn, token)
			}
		}
	}()
}

type routerConn struct {
	stream rpb.RouterService_StreamClient
	buf    bytes.Buffer
}

func (r *routerConn) Read(p []byte) (int, error) {
	for r.buf.Len() == 0 {
		frame, err := r.stream.Recv()
		if err != nil {
			return 0, io.EOF
		}
		r.buf.Write(frame.GetPayload())
	}
	return r.buf.Read(p)
}

func (r *routerConn) send(msg map[string]any) {
	line, _ := json.Marshal(msg)
	_ = r.stream.Send(&rpb.StreamRequest{Payload: append(line, '\n'), FrameType: rpb.FrameType_FRAME_TYPE_DATA})
}

func serveFakeSession(ctx context.Context, conn *grpc.ClientConn, token string) {
	sctx := metadata.AppendToOutgoingContext(ctx, "authorization", "Bearer "+token)
	stream, err := rpb.NewRouterServiceClient(conn).Stream(sctx)
	if err != nil {
		return
	}
	defer stream.CloseSend() //nolint:errcheck
	rc := &routerConn{stream: stream}
	lines := bufio.NewScanner(rc)
	lines.Buffer(make([]byte, 1<<20), 64<<20)
	next := func() map[string]any {
		if !lines.Scan() {
			return nil
		}
		var m map[string]any
		_ = json.Unmarshal(lines.Bytes(), &m)
		return m
	}
	req := next()
	if req == nil {
		return
	}
	path, _ := req["path"].(string)
	errorMsg := func(msg, kind string) map[string]any {
		m := map[string]any{"type": "Error", "message": msg}
		if kind != "" {
			m["kind"] = kind
		}
		return m
	}
	switch req["type"] {
	case "Exec":
		var argv []string
		for _, a := range req["argv"].([]any) {
			argv = append(argv, a.(string))
		}
		if argv[0] == "/denied" {
			rc.send(errorMsg("command not allowed by host policy: /denied", "denied"))
			return
		}
		cmd := exec.Command(argv[0], argv[1:]...)
		var stdout, stderr bytes.Buffer
		cmd.Stdout, cmd.Stderr = &stdout, &stderr
		// The provisioner closes stdin at once.
		if m := next(); m == nil || m["type"] != "StdinClose" {
			rc.send(errorMsg("expected StdinClose", ""))
			return
		}
		if err := cmd.Start(); err != nil {
			rc.send(errorMsg("spawn failed: "+err.Error(), ""))
			return
		}
		rc.send(map[string]any{"type": "Started", "pid": cmd.Process.Pid})
		_ = cmd.Wait()
		if stdout.Len() > 0 {
			rc.send(map[string]any{"type": "Stdout", "data": base64.StdEncoding.EncodeToString(stdout.Bytes())})
		}
		if stderr.Len() > 0 {
			rc.send(map[string]any{"type": "Stderr", "data": base64.StdEncoding.EncodeToString(stderr.Bytes())})
		}
		rc.send(map[string]any{"type": "Exit", "code": cmd.ProcessState.ExitCode()})
	case "ReadFile":
		data, err := os.ReadFile(path)
		if errors.Is(err, os.ErrNotExist) {
			rc.send(errorMsg("read: not found", "not_found"))
			return
		}
		rc.send(map[string]any{"type": "FileData", "data": base64.StdEncoding.EncodeToString(data)})
	case "WriteFile":
		data, _ := base64.StdEncoding.DecodeString(req["data"].(string))
		_ = os.MkdirAll(filepath.Dir(path), 0o755)
		if err := os.WriteFile(path, data, os.FileMode(req["mode"].(float64))); err != nil {
			rc.send(errorMsg(err.Error(), ""))
			return
		}
		rc.send(map[string]any{"type": "Done"})
	case "RemoveFile":
		_ = os.Remove(path)
		rc.send(map[string]any{"type": "Done"})
	case "RemoveAll":
		_ = os.RemoveAll(path)
		rc.send(map[string]any{"type": "Done"})
	case "MkdirAll":
		_ = os.MkdirAll(path, 0o755)
		rc.send(map[string]any{"type": "Done"})
	}
	// Wait for the provisioner to close, as the real agent lingers.
	_, _ = io.Copy(io.Discard, rc)
}

// newTestAgentHost wires an AgentHost to a fake controller, the real router
// and a fake agent.
func newTestAgentHost(t *testing.T) (*AgentHost, *fakeController) {
	t.Helper()
	t.Setenv("ROUTER_KEY", testAgentRouterKey)
	router := serveGRPC(t, func(s *grpc.Server) { rpb.RegisterRouterServiceServer(s, &service.RouterService{}) })
	ctl := &fakeController{router: router, sessions: make(chan string, 16), available: true}
	controller := serveGRPC(t, func(s *grpc.Server) { hpb.RegisterHostAgentServiceServer(s, ctl) })
	fakeAgent(t, router, ctl.sessions)

	h, err := ConnectAgent(AgentConnectConfig{
		ControllerEndpoint: controller,
		Namespace:          "lab",
		Name:               "mac-lab-07",
		DialToken:          "dial-token",
		dialOptions:        []grpc.DialOption{grpc.WithTransportCredentials(insecure.NewCredentials())},
	})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = h.Close() })
	return h, ctl
}

func TestAgentHost_runCommandAndExec(t *testing.T) {
	h, _ := newTestAgentHost(t)
	ctx := context.Background()

	res, err := h.RunCommand(ctx, "echo out; echo err >&2; exit 3")
	if err != nil {
		t.Fatal(err)
	}
	if res.Stdout != "out\n" || res.Stderr != "err\n" || res.ExitCode != 3 {
		t.Fatalf("result %+v", res)
	}

	res, err = h.Exec(ctx, []string{"printf", "%s|", "a b", "it's"})
	if err != nil {
		t.Fatal(err)
	}
	if res.Stdout != "a b|it's|" || res.ExitCode != 0 {
		t.Fatalf("argv not passed verbatim: %+v", res)
	}

	// A command that reads stdin sees EOF, as over SSH.
	res, err = h.Exec(ctx, []string{"cat"})
	if err != nil || res.ExitCode != 0 {
		t.Fatalf("cat: %+v %v", res, err)
	}
}

func TestAgentHost_spawnFailureIsExit127(t *testing.T) {
	h, _ := newTestAgentHost(t)
	res, err := h.Exec(context.Background(), []string{"/nonexistent/binary"})
	if err != nil {
		t.Fatal(err)
	}
	if res.ExitCode != 127 || !strings.Contains(res.Stderr, "spawn failed") {
		t.Fatalf("result %+v", res)
	}
}

func TestAgentHost_policyDenial(t *testing.T) {
	h, _ := newTestAgentHost(t)
	_, err := h.Exec(context.Background(), []string{"/denied"})
	if !errors.Is(err, ErrHostPolicyDenied) {
		t.Fatalf("err = %v, want ErrHostPolicyDenied", err)
	}
}

func TestAgentHost_files(t *testing.T) {
	h, _ := newTestAgentHost(t)
	ctx := context.Background()
	dir := t.TempDir()
	path := filepath.Join(dir, "inst", "exporter.yaml")

	changed, diff, err := h.ReconcileFile(ctx, path, "token: one\n")
	if err != nil || !changed || diff != "created "+path {
		t.Fatalf("create: %v %q %v", changed, diff, err)
	}
	if fi, err := os.Stat(path); err != nil || fi.Mode().Perm() != 0o600 {
		t.Fatalf("mode: %v %v", fi, err)
	}

	changed, _, err = h.ReconcileFile(ctx, path, "token: one\n")
	if err != nil || changed {
		t.Fatalf("unchanged content rewritten: %v %v", changed, err)
	}

	changed, diff, err = h.ReconcileFile(ctx, path, "token: two\n")
	if err != nil || !changed {
		t.Fatalf("update: %v %v", changed, err)
	}
	if strings.Contains(diff, "one") || strings.Contains(diff, "two") {
		t.Fatalf("diff leaks the token: %q", diff)
	}

	// Large enough to span many frames.
	big := strings.Repeat("0123456789abcdef", 64<<10)
	if _, _, err := h.ReconcileFile(ctx, filepath.Join(dir, "big"), big); err != nil {
		t.Fatal(err)
	}
	if got, _ := os.ReadFile(filepath.Join(dir, "big")); string(got) != big {
		t.Fatal("large file corrupted")
	}

	if err := h.MkdirAll(ctx, filepath.Join(dir, "a", "b")); err != nil {
		t.Fatal(err)
	}
	if err := h.RemoveFile(ctx, path); err != nil {
		t.Fatal(err)
	}
	if err := h.RemoveFile(ctx, path); err != nil {
		t.Fatalf("absent file: %v", err)
	}
	if err := h.RemoveAll(ctx, filepath.Join(dir, "a")); err != nil {
		t.Fatal(err)
	}
	if _, err := os.Stat(filepath.Join(dir, "a")); !os.IsNotExist(err) {
		t.Fatal("tree not removed")
	}
}

func TestAgentHost_unavailableAgent(t *testing.T) {
	h, ctl := newTestAgentHost(t)
	ctl.available = false
	_, err := h.RunCommand(context.Background(), "true")
	if status.Code(errors.Unwrap(err)) != codes.Unavailable {
		t.Fatalf("err = %v, want Unavailable", err)
	}
}

func TestAgentHost_timeout(t *testing.T) {
	h, _ := newTestAgentHost(t)
	ctx, cancel := context.WithTimeout(context.Background(), 300*time.Millisecond)
	defer cancel()
	start := time.Now()
	_, err := h.RunCommand(ctx, "sleep 10")
	if err == nil || time.Since(start) > 5*time.Second {
		t.Fatalf("err = %v after %v", err, time.Since(start))
	}
}

func TestAgentHost_concurrentOperations(t *testing.T) {
	h, _ := newTestAgentHost(t)
	errs := make(chan error, 8)
	for i := range 8 {
		go func() {
			res, err := h.Exec(context.Background(), []string{"sh", "-c", "sleep 0.1; echo " + string(rune('a'+i))})
			if err == nil && res.Stdout != string(rune('a'+i))+"\n" {
				err = errors.New("crossed output: " + res.Stdout)
			}
			errs <- err
		}()
	}
	for range 8 {
		if err := <-errs; err != nil {
			t.Fatal(err)
		}
	}
}
