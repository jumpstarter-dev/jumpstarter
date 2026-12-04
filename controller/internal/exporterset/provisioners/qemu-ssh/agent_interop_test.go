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

// TestLaunchd_realAgentAndLaunchd deploys a LaunchAgent for real: the
// provisioner drives the real agent through the real router, and the agent
// runs launchctl in the caller's user/<uid> domain. A stand-in `jmp` records
// its arguments and sleeps. macOS only; set JUMPSTARTER_LAUNCHD_E2E=1 and
// JUMPSTARTER_EXEC_BIN.
func TestLaunchd_realAgentAndLaunchd(t *testing.T) {
	bin := os.Getenv("JUMPSTARTER_EXEC_BIN")
	if bin == "" || os.Getenv("JUMPSTARTER_LAUNCHD_E2E") != "1" {
		t.Skip("set JUMPSTARTER_LAUNCHD_E2E=1 and JUMPSTARTER_EXEC_BIN on a macOS host")
	}
	t.Setenv("ROUTER_KEY", testAgentRouterKey)
	router := serveGRPC(t, func(s *grpc.Server) { rpb.RegisterRouterServiceServer(s, &service.RouterService{}) })
	ctl := &interopController{router: router}
	controller := serveGRPC(t, func(s *grpc.Server) { hpb.RegisterHostAgentServiceServer(s, ctl) })

	dir := shortTempDir(t)
	base := filepath.Join(dir, "instances")
	if err := os.MkdirAll(base, 0o755); err != nil {
		t.Fatal(err)
	}
	token := filepath.Join(dir, "token")
	if err := os.WriteFile(token, []byte("agent-token"), 0o600); err != nil {
		t.Fatal(err)
	}
	jmp := filepath.Join(dir, "jmp")
	if err := os.WriteFile(jmp, []byte("#!/bin/sh\necho \"$@\" > \"$PWD/ran\"\necho \"$TMPDIR\" >> \"$PWD/ran\"\nexec sleep 300\n"), 0o755); err != nil {
		t.Fatal(err)
	}

	agent := exec.Command(bin, "connect",
		"--endpoint", "http://"+controller, "--namespace", "lab", "--name", "mac-lab-07",
		"--token-file", token, "--base-dir", base, "--allow", launchctlPath)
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

	p, es, params, _, exporter := sshGoldenFixture(t)
	exporter.Name = "e2e-launchd-" + strings.ToLower(strings.ReplaceAll(t.Name(), "_", "-"))[:8]
	params["deployment"] = DeploymentLaunchd
	params["launchd"] = map[string]any{"jmp": jmp}
	lp, err := ParseNative(DeploymentLaunchd, params)
	if err != nil {
		t.Fatal(err)
	}
	inst, err := newNativeInstance(DeploymentLaunchd, base, int64(os.Getuid()), exporter.Name, lp)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = exec.Command(launchctlPath, "bootout", inst.Service).Run() })

	ctx := context.Background()
	deadline := time.Now().Add(15 * time.Second)
	for {
		err := p.deployNative(ctx, h, es, params, exporter, "CA", inst, lp, nativeEnv(inst, 0, defaultHostRanges()))
		if err == nil {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("deploy: %v", err)
		}
		time.Sleep(200 * time.Millisecond)
	}

	ran := filepath.Join(inst.Dir, "ran")
	for deadline := time.Now().Add(15 * time.Second); ; time.Sleep(100 * time.Millisecond) {
		if b, err := os.ReadFile(ran); err == nil && strings.Count(string(b), "\n") >= 2 {
			lines := strings.Split(strings.TrimSpace(string(b)), "\n")
			if lines[0] != "run --exporter-config "+inst.Config || lines[1] != inst.RuntimeDir {
				t.Fatalf("launchd ran jmp with %q", lines)
			}
			break
		}
		if time.Now().After(deadline) {
			out, _ := exec.Command(launchctlPath, "print", inst.Service).CombinedOutput()
			t.Fatalf("the LaunchAgent never ran jmp:\n%s", out)
		}
	}
	if out, err := exec.Command(launchctlPath, "print", inst.Service).CombinedOutput(); err != nil ||
		!strings.Contains(string(out), "state = running") {
		t.Fatalf("job not running: %v\n%s", err, out)
	}

	// Deploying again converges (bootout, bootstrap).
	if err := p.deployNative(ctx, h, es, params, exporter, "CA", inst, lp, nativeEnv(inst, 0, defaultHostRanges())); err != nil {
		t.Fatalf("redeploy: %v", err)
	}

	p.teardownNative(ctx, h, DeploymentLaunchd, exporter.Name, inst.Service, inst.Dir)
	if err := exec.Command(launchctlPath, "print", inst.Service).Run(); err == nil {
		t.Error("job still loaded after teardown")
	}
	if _, err := os.Stat(inst.Dir); !os.IsNotExist(err) {
		t.Error("instance directory left behind")
	}
}

// TestSystemd_realAgentAndSystemd deploys a systemd user unit for real: the
// provisioner drives the real agent through the real router, and the agent
// runs `systemctl --user` against the caller's user manager. A stand-in `jmp`
// records its arguments and sleeps. Linux only, with a running user manager
// (XDG_RUNTIME_DIR set); set JUMPSTARTER_SYSTEMD_E2E=1 and
// JUMPSTARTER_EXEC_BIN.
func TestSystemd_realAgentAndSystemd(t *testing.T) {
	bin := os.Getenv("JUMPSTARTER_EXEC_BIN")
	if bin == "" || os.Getenv("JUMPSTARTER_SYSTEMD_E2E") != "1" {
		t.Skip("set JUMPSTARTER_SYSTEMD_E2E=1 and JUMPSTARTER_EXEC_BIN on a Linux host with a user manager")
	}
	t.Setenv("ROUTER_KEY", testAgentRouterKey)
	router := serveGRPC(t, func(s *grpc.Server) { rpb.RegisterRouterServiceServer(s, &service.RouterService{}) })
	ctl := &interopController{router: router}
	controller := serveGRPC(t, func(s *grpc.Server) { hpb.RegisterHostAgentServiceServer(s, ctl) })

	dir := shortTempDir(t)
	base := filepath.Join(dir, "instances")
	if err := os.MkdirAll(base, 0o755); err != nil {
		t.Fatal(err)
	}
	token := filepath.Join(dir, "token")
	if err := os.WriteFile(token, []byte("agent-token"), 0o600); err != nil {
		t.Fatal(err)
	}
	jmp := filepath.Join(dir, "jmp")
	if err := os.WriteFile(jmp, []byte("#!/bin/sh\necho \"$@\" > \"$PWD/ran\"\necho \"$TMPDIR\" >> \"$PWD/ran\"\nexec sleep 300\n"), 0o755); err != nil {
		t.Fatal(err)
	}

	agent := exec.Command(bin, "connect",
		"--endpoint", "http://"+controller, "--namespace", "lab", "--name", "linux-lab-03",
		"--token-file", token, "--base-dir", base, "--allow", systemctlPath)
	if err := agent.Start(); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = agent.Process.Kill(); _ = agent.Wait() })

	h, err := ConnectAgent(AgentConnectConfig{
		ControllerEndpoint: controller, Namespace: "lab", Name: "linux-lab-03", DialToken: "dial-token",
		dialOptions: []grpc.DialOption{grpc.WithTransportCredentials(insecure.NewCredentials())},
	})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = h.Close() })

	p, es, params, _, exporter := sshGoldenFixture(t)
	exporter.Name = "e2e-systemd"
	params["deployment"] = DeploymentSystemd
	params["systemd"] = map[string]any{"jmp": jmp}
	np, err := ParseNative(DeploymentSystemd, params)
	if err != nil {
		t.Fatal(err)
	}
	inst, err := newNativeInstance(DeploymentSystemd, base, int64(os.Getuid()), exporter.Name, np)
	if err != nil {
		t.Fatal(err)
	}
	systemctl := func(args ...string) (string, error) {
		out, err := exec.Command(systemctlPath, append([]string{"--user"}, args...)...).CombinedOutput()
		return strings.TrimSpace(string(out)), err
	}
	t.Cleanup(func() {
		for _, verb := range []string{"stop", "disable"} {
			_ = exec.Command(systemctlPath, "--user", verb, inst.Service).Run()
		}
	})

	ctx := context.Background()
	deadline := time.Now().Add(15 * time.Second)
	for {
		err := p.deployNative(ctx, h, es, params, exporter, "CA", inst, np, nativeEnv(inst, 0, defaultHostRanges()))
		if err == nil {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("deploy: %v", err)
		}
		time.Sleep(200 * time.Millisecond)
	}

	ran := filepath.Join(inst.Dir, "ran")
	for deadline := time.Now().Add(15 * time.Second); ; time.Sleep(100 * time.Millisecond) {
		if b, err := os.ReadFile(ran); err == nil && strings.Count(string(b), "\n") >= 2 {
			lines := strings.Split(strings.TrimSpace(string(b)), "\n")
			if lines[0] != "run --exporter-config "+inst.Config || lines[1] != inst.RuntimeDir {
				t.Fatalf("systemd ran jmp with %q", lines)
			}
			break
		}
		if time.Now().After(deadline) {
			out, _ := systemctl("status", inst.Service)
			t.Fatalf("the unit never ran jmp:\n%s", out)
		}
	}
	if out, err := systemctl("is-active", inst.Service); err != nil || out != "active" {
		t.Fatalf("unit not active: %q %v", out, err)
	}

	// Deploying again converges (link --force, daemon-reload, restart).
	if err := p.deployNative(ctx, h, es, params, exporter, "CA", inst, np, nativeEnv(inst, 0, defaultHostRanges())); err != nil {
		t.Fatalf("redeploy: %v", err)
	}
	if out, err := systemctl("is-active", inst.Service); err != nil || out != "active" {
		t.Fatalf("unit not active after redeploy: %q %v", out, err)
	}

	p.teardownNative(ctx, h, DeploymentSystemd, exporter.Name, inst.Service, inst.Dir)
	if out, _ := systemctl("is-active", inst.Service); out == "active" {
		t.Error("unit still active after teardown")
	}
	if out, _ := systemctl("list-unit-files", inst.Service); strings.Contains(out, inst.Service) {
		t.Errorf("unit still linked after teardown:\n%s", out)
	}
	if _, err := os.Stat(inst.Dir); !os.IsNotExist(err) {
		t.Error("instance directory left behind")
	}
}

// shortTempDir is a temporary directory with a short path: the default one
// on macOS (/private/var/folders/…) leaves no room under the Unix socket
// path limit for the QEMU driver's sockets, which placement then refuses.
func shortTempDir(t *testing.T) string {
	t.Helper()
	dir, err := os.MkdirTemp("/tmp", "jx")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = os.RemoveAll(dir) })
	real, err := filepath.EvalSymlinks(dir)
	if err != nil {
		t.Fatal(err)
	}
	return real
}
