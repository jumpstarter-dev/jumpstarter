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
	"bytes"
	"context"
	"crypto/tls"
	"crypto/x509"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"net"
	"os"
	"sync"

	"github.com/google/go-cmp/cmp"
	"google.golang.org/grpc"
	"google.golang.org/grpc/credentials"
	"google.golang.org/grpc/metadata"

	hpb "github.com/jumpstarter-dev/jumpstarter/controller/internal/protocol/jumpstarter/hostagent/v1"
	rpb "github.com/jumpstarter-dev/jumpstarter/controller/internal/protocol/jumpstarter/v1"
)

// ErrHostPolicyDenied is returned when a host agent's local policy refuses
// an operation (a command not on its allowlist, a path outside its base
// directory). Retrying cannot help; the host owner controls the policy.
var ErrHostPolicyDenied = errors.New("refused by host agent policy")

// agentFrameBytes is the payload size of the DATA frames AgentHost sends.
const agentFrameBytes = 32 * 1024

// AgentConnectConfig holds what AgentHost needs to reach a host agent.
type AgentConnectConfig struct {
	// ControllerEndpoint is the controller's gRPC endpoint, host:port.
	ControllerEndpoint string
	// CABundle is the PEM CA bundle that verifies the controller and routers.
	// Empty means the system roots.
	CABundle string
	// Namespace and Name identify the HostAgent.
	Namespace string
	Name      string
	// DialToken is the HostAgent's dial credential.
	DialToken string

	// dialOptions replaces the transport credentials, for tests.
	dialOptions []grpc.DialOption
}

// AgentHost implements RemoteHost over a host agent that dialed out to the
// controller (JEP-0021). Each operation is one session: the controller hands
// this side and the agent the same router stream, and they exchange one
// jumpstarter-exec NDJSON request and its reply on it.
//
// AgentHost is safe for concurrent use: every operation has its own stream.
type AgentHost struct {
	cfg        AgentConnectConfig
	controller *grpc.ClientConn
	transport  []grpc.DialOption

	mu      sync.Mutex
	routers map[string]*grpc.ClientConn
}

var _ RemoteHost = (*AgentHost)(nil)

// ConnectAgent prepares an AgentHost. Connections are made lazily, on the
// first operation.
func ConnectAgent(cfg AgentConnectConfig) (*AgentHost, error) {
	transport := cfg.dialOptions
	if transport == nil {
		tlsCfg := &tls.Config{MinVersion: tls.VersionTLS12}
		if cfg.CABundle != "" {
			pool := x509.NewCertPool()
			if !pool.AppendCertsFromPEM([]byte(cfg.CABundle)) {
				return nil, fmt.Errorf("CA bundle for host agent %s/%s contains no certificates",
					cfg.Namespace, cfg.Name)
			}
			tlsCfg.RootCAs = pool
		}
		transport = []grpc.DialOption{grpc.WithTransportCredentials(credentials.NewTLS(tlsCfg))}
	}
	conn, err := grpc.NewClient(cfg.ControllerEndpoint, transport...)
	if err != nil {
		return nil, fmt.Errorf("controller client for %s: %w", cfg.ControllerEndpoint, err)
	}
	return &AgentHost{
		cfg:        cfg,
		controller: conn,
		transport:  transport,
		routers:    map[string]*grpc.ClientConn{},
	}, nil
}

func (h *AgentHost) String() string {
	return "host agent " + h.cfg.Namespace + "/" + h.cfg.Name
}

// agentMessage is any message the agent sends.
type agentMessage struct {
	Type    string `json:"type"`
	Pid     uint32 `json:"pid,omitempty"`
	Data    string `json:"data,omitempty"`
	Code    *int   `json:"code,omitempty"`
	Message string `json:"message,omitempty"`
	Kind    string `json:"kind,omitempty"`
}

// The requests AgentHost sends.
type (
	execRequest struct {
		Type string     `json:"type"`
		Argv []string   `json:"argv"`
		Env  [][]string `json:"env"`
	}
	pathRequest struct {
		Type string `json:"type"`
		Path string `json:"path"`
	}
	writeFileRequest struct {
		Type string `json:"type"`
		Path string `json:"path"`
		Data string `json:"data"`
		Mode uint32 `json:"mode"`
	}
	bareRequest struct {
		Type string `json:"type"`
	}
)

// agentError turns an Error message into a Go error, mapping its kind.
func (h *AgentHost) agentError(op string, m agentMessage) error {
	switch m.Kind {
	case "not_found":
		return fmt.Errorf("%s on %s: %s: %w", op, h, m.Message, os.ErrNotExist)
	case "denied":
		return fmt.Errorf("%s on %s: %s: %w", op, h, m.Message, ErrHostPolicyDenied)
	default:
		return fmt.Errorf("%s on %s: %s", op, h, m.Message)
	}
}

// session runs one session: it sends requests, then passes each reply to
// handle until handle reports the session is complete.
func (h *AgentHost) session(
	ctx context.Context,
	requests []any,
	handle func(agentMessage) (done bool, err error),
) error {
	if _, ok := ctx.Deadline(); !ok {
		var cancel context.CancelFunc
		ctx, cancel = context.WithTimeout(ctx, defaultCommandTimeout)
		defer cancel()
	}

	dctx := metadata.AppendToOutgoingContext(ctx,
		"authorization", "Bearer "+h.cfg.DialToken,
		"jumpstarter-kind", "HostAgentDialer",
		"jumpstarter-namespace", h.cfg.Namespace,
		"jumpstarter-name", h.cfg.Name,
	)
	dial, err := hpb.NewHostAgentServiceClient(h.controller).Dial(dctx, &hpb.DialRequest{
		Namespace: h.cfg.Namespace,
		Name:      h.cfg.Name,
	})
	if err != nil {
		return fmt.Errorf("open session to %s: %w", h, err)
	}

	router, err := h.router(dial.GetRouterEndpoint())
	if err != nil {
		return err
	}
	sctx, cancel := context.WithCancel(ctx)
	defer cancel()
	sctx = metadata.AppendToOutgoingContext(sctx, "authorization", "Bearer "+dial.GetRouterToken())
	stream, err := rpb.NewRouterServiceClient(router).Stream(sctx)
	if err != nil {
		return fmt.Errorf("join router stream for %s: %w", h, err)
	}

	for _, req := range requests {
		line, err := json.Marshal(req)
		if err != nil {
			return err
		}
		line = append(line, '\n')
		for len(line) > 0 {
			n := min(len(line), agentFrameBytes)
			if err := stream.Send(&rpb.StreamRequest{
				Payload:   line[:n],
				FrameType: rpb.FrameType_FRAME_TYPE_DATA,
			}); err != nil {
				return fmt.Errorf("send to %s: %w", h, err)
			}
			line = line[n:]
		}
	}

	var buf []byte
	for {
		frame, err := stream.Recv()
		if err != nil {
			if ctx.Err() != nil {
				return fmt.Errorf("session with %s timed out: %w", h, ctx.Err())
			}
			return fmt.Errorf("session with %s ended before a reply: %w", h, err)
		}
		switch frame.GetFrameType() {
		case rpb.FrameType_FRAME_TYPE_DATA:
		case rpb.FrameType_FRAME_TYPE_PING:
			continue
		default:
			return fmt.Errorf("session with %s ended: %s", h, frame.GetFrameType())
		}
		buf = append(buf, frame.GetPayload()...)
		for {
			i := bytes.IndexByte(buf, '\n')
			if i < 0 {
				break
			}
			var m agentMessage
			if err := json.Unmarshal(buf[:i], &m); err != nil {
				return fmt.Errorf("bad message from %s: %w", h, err)
			}
			buf = buf[i+1:]
			done, err := handle(m)
			if err != nil || done {
				// The reply is in; closing our side lets the router end the stream.
				_ = stream.CloseSend()
				return err
			}
		}
	}
}

func (h *AgentHost) router(endpoint string) (*grpc.ClientConn, error) {
	h.mu.Lock()
	defer h.mu.Unlock()
	if c, ok := h.routers[endpoint]; ok {
		return c, nil
	}
	if _, _, err := net.SplitHostPort(endpoint); err != nil {
		return nil, fmt.Errorf("router endpoint %q for %s: %w", endpoint, h, err)
	}
	c, err := grpc.NewClient(endpoint, h.transport...)
	if err != nil {
		return nil, fmt.Errorf("router client for %s: %w", endpoint, err)
	}
	h.routers[endpoint] = c
	return c, nil
}

// RunCommand runs a shell command line as `/bin/sh -c cmd`. An agent with a
// command allowlist refuses it unless /bin/sh is allowed.
func (h *AgentHost) RunCommand(ctx context.Context, cmd string) (CommandResult, error) {
	return h.Exec(ctx, []string{"/bin/sh", "-c", cmd})
}

// Exec runs argv on the host. stdin is closed at once, as for an SSH command
// without input.
func (h *AgentHost) Exec(ctx context.Context, argv []string) (CommandResult, error) {
	if len(argv) == 0 {
		return CommandResult{}, fmt.Errorf("exec on %s: empty argv", h)
	}
	var stdout, stderr bytes.Buffer
	var result CommandResult
	err := h.session(ctx,
		[]any{
			execRequest{Type: "Exec", Argv: argv, Env: [][]string{}},
			bareRequest{Type: "StdinClose"},
		},
		func(m agentMessage) (bool, error) {
			switch m.Type {
			case "Started":
				return false, nil
			case "Stdout", "Stderr":
				data, err := base64.StdEncoding.DecodeString(m.Data)
				if err != nil {
					return true, fmt.Errorf("bad %s from %s: %w", m.Type, h, err)
				}
				if m.Type == "Stdout" {
					stdout.Write(data)
				} else {
					stderr.Write(data)
				}
				return false, nil
			case "Exit":
				result.ExitCode = -1 // killed by a signal
				if m.Code != nil {
					result.ExitCode = *m.Code
				}
				return true, nil
			case "Error":
				if m.Kind == "" {
					// The command could not be started, which a shell reports
					// as exit status 127.
					stderr.WriteString(m.Message + "\n")
					result.ExitCode = 127
					return true, nil
				}
				return true, h.agentError("exec "+argv[0], m)
			default:
				return true, fmt.Errorf("unexpected %s from %s", m.Type, h)
			}
		})
	if err != nil {
		return CommandResult{}, err
	}
	result.Stdout = stdout.String()
	result.Stderr = stderr.String()
	return result, nil
}

// fileOp runs a file operation whose reply is Done.
func (h *AgentHost) fileOp(ctx context.Context, op string, req any) error {
	if err := ctx.Err(); err != nil {
		return fmt.Errorf("%s on %s: %w", op, h, err)
	}
	return h.session(ctx, []any{req}, func(m agentMessage) (bool, error) {
		switch m.Type {
		case "Done":
			return true, nil
		case "Error":
			return true, h.agentError(op, m)
		default:
			return true, fmt.Errorf("unexpected %s from %s", m.Type, h)
		}
	})
}

func (h *AgentHost) readFile(ctx context.Context, path string) (string, error) {
	var content string
	err := h.session(ctx, []any{pathRequest{Type: "ReadFile", Path: path}}, func(m agentMessage) (bool, error) {
		switch m.Type {
		case "FileData":
			data, err := base64.StdEncoding.DecodeString(m.Data)
			if err != nil {
				return true, fmt.Errorf("bad file data from %s: %w", h, err)
			}
			content = string(data)
			return true, nil
		case "Error":
			return true, h.agentError("read "+path, m)
		default:
			return true, fmt.Errorf("unexpected %s from %s", m.Type, h)
		}
	})
	return content, err
}

func (h *AgentHost) writeFile(ctx context.Context, path, content string) error {
	return h.fileOp(ctx, "write "+path, writeFileRequest{
		Type: "WriteFile",
		Path: path,
		Data: base64.StdEncoding.EncodeToString([]byte(content)),
		Mode: 0o600,
	})
}

// ReconcileFile writes content to path only if the file doesn't exist or
// differs, as SSHHost does. The agent creates parent directories.
func (h *AgentHost) ReconcileFile(ctx context.Context, path, content string) (bool, string, error) {
	if err := ctx.Err(); err != nil {
		return false, "", fmt.Errorf("reconcile %s on %s: %w", path, h, err)
	}
	existing, err := h.readFile(ctx, path)
	if err != nil {
		if !errors.Is(err, os.ErrNotExist) {
			return false, "", err
		}
		if err := h.writeFile(ctx, path, content); err != nil {
			return false, "", err
		}
		return true, fmt.Sprintf("created %s", path), nil
	}
	if existing == content {
		return false, "", nil
	}
	diff := SanitizeDiff(cmp.Diff(existing, content))
	if err := h.writeFile(ctx, path, content); err != nil {
		return false, "", err
	}
	return true, diff, nil
}

// RemoveFile deletes a file. No error if it doesn't exist.
func (h *AgentHost) RemoveFile(ctx context.Context, path string) error {
	return h.fileOp(ctx, "remove "+path, pathRequest{Type: "RemoveFile", Path: path})
}

// RemoveAll deletes a directory tree. No error if it doesn't exist.
func (h *AgentHost) RemoveAll(ctx context.Context, path string) error {
	return h.fileOp(ctx, "remove "+path, pathRequest{Type: "RemoveAll", Path: path})
}

// MkdirAll creates a directory and all parents.
func (h *AgentHost) MkdirAll(ctx context.Context, path string) error {
	return h.fileOp(ctx, "mkdir "+path, pathRequest{Type: "MkdirAll", Path: path})
}

// Close releases the controller and router connections.
func (h *AgentHost) Close() error {
	h.mu.Lock()
	defer h.mu.Unlock()
	errs := []error{h.controller.Close()}
	for _, c := range h.routers {
		errs = append(errs, c.Close())
	}
	h.routers = map[string]*grpc.ClientConn{}
	return errors.Join(errs...)
}
