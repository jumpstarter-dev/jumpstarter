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

package service

import (
	"context"
	"net"
	"testing"
	"time"

	"github.com/golang-jwt/jwt/v5"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/credentials/insecure"
	"google.golang.org/grpc/metadata"
	"google.golang.org/grpc/status"
	"google.golang.org/grpc/test/bufconn"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/apiserver/pkg/authentication/authenticator"
	"k8s.io/apiserver/pkg/authentication/user"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"

	jumpstarterdevv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/v1alpha1"
	"github.com/jumpstarter-dev/jumpstarter/controller/internal/authentication"
	"github.com/jumpstarter-dev/jumpstarter/controller/internal/authorization"
	"github.com/jumpstarter-dev/jumpstarter/controller/internal/config"
	hpb "github.com/jumpstarter-dev/jumpstarter/controller/internal/protocol/jumpstarter/hostagent/v1"
	"github.com/jumpstarter-dev/jumpstarter/controller/internal/service/auth"
)

const testPrefix = "internal:"

// tokenIsUsername authenticates any bearer token as the user it names, so a
// test presents a subject directly and the real authorizer decides.
type tokenIsUsername struct{}

func (tokenIsUsername) AuthenticateContext(ctx context.Context) (*authenticator.Response, bool, error) {
	token, err := authentication.BearerTokenFromContext(ctx)
	if err != nil {
		return nil, false, err
	}
	return &authenticator.Response{User: &user.DefaultInfo{Name: token}}, true, nil
}

type hostAgentHarness struct {
	t      *testing.T
	client client.Client
	agent  *jumpstarterdevv1alpha1.HostAgent
	conn   *grpc.ClientConn
}

func newHostAgentHarness(t *testing.T) *hostAgentHarness {
	t.Helper()
	t.Setenv("ROUTER_KEY", testRouterKey)

	scheme := runtime.NewScheme()
	if err := jumpstarterdevv1alpha1.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	agent := &jumpstarterdevv1alpha1.HostAgent{
		ObjectMeta: metav1.ObjectMeta{
			Name: "mac-lab-07", Namespace: "lab", UID: types.UID("uid-1"),
			Labels: map[string]string{"site": "b"},
		},
	}
	kc := fake.NewClientBuilder().WithScheme(scheme).
		WithObjects(agent).
		WithStatusSubresource(&jumpstarterdevv1alpha1.HostAgent{}).
		Build()

	attr := authorization.NewMetadataAttributesGetter(authorization.MetadataAttributesGetterConfig{
		NamespaceKey: "jumpstarter-namespace",
		ResourceKey:  "jumpstarter-kind",
		NameKey:      "jumpstarter-name",
	})
	svc := &HostAgentService{
		Client: kc,
		Auth:   auth.NewAuth(kc, tokenIsUsername{}, authorization.NewBasicAuthorizer(kc, testPrefix, false), attr),
		Router: config.Router{
			"a": {Endpoint: "router-a.example.com:443", Labels: map[string]string{"site": "a"}},
			"b": {Endpoint: "router-b.example.com:443", Labels: map[string]string{"site": "b"}},
		},
	}

	lis := bufconn.Listen(bufconnSize)
	gs := grpc.NewServer()
	hpb.RegisterHostAgentServiceServer(gs, svc)
	go func() { _ = gs.Serve(lis) }()
	t.Cleanup(gs.Stop)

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
	return &hostAgentHarness{t: t, client: kc, agent: agent, conn: conn}
}

// as returns a context presenting subject as kind for the harness's agent.
func (h *hostAgentHarness) as(ctx context.Context, kind, subject string) context.Context {
	return metadata.AppendToOutgoingContext(ctx,
		"authorization", "Bearer "+testPrefix+subject,
		"jumpstarter-kind", kind,
		"jumpstarter-namespace", h.agent.Namespace,
		"jumpstarter-name", h.agent.Name,
	)
}

func (h *hostAgentHarness) asAgent(ctx context.Context) context.Context {
	return h.as(ctx, "HostAgent", h.agent.InternalSubject())
}

func (h *hostAgentHarness) asDialer(ctx context.Context) context.Context {
	return h.as(ctx, "HostAgentDialer", h.agent.DialSubject())
}

func (h *hostAgentHarness) api() hpb.HostAgentServiceClient {
	return hpb.NewHostAgentServiceClient(h.conn)
}

func (h *hostAgentHarness) fetch() *jumpstarterdevv1alpha1.HostAgent {
	h.t.Helper()
	var got jumpstarterdevv1alpha1.HostAgent
	if err := h.client.Get(context.Background(), client.ObjectKeyFromObject(h.agent), &got); err != nil {
		h.t.Fatal(err)
	}
	return &got
}

// listen opens the agent's stream and waits until the controller has it.
func (h *hostAgentHarness) listen(ctx context.Context) hpb.HostAgentService_ListenClient {
	h.t.Helper()
	stream, err := h.api().Listen(h.asAgent(ctx), &hpb.ListenRequest{AgentVersion: "1.2.3"})
	if err != nil {
		h.t.Fatal(err)
	}
	h.eventually(func() bool { return h.fetch().IsConnected() }, "agent to be marked connected")
	return stream
}

func (h *hostAgentHarness) eventually(cond func() bool, what string) {
	h.t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for !cond() {
		if time.Now().After(deadline) {
			h.t.Fatalf("timed out waiting for %s", what)
		}
		time.Sleep(10 * time.Millisecond)
	}
}

func requireCode(t *testing.T, err error, want codes.Code) {
	t.Helper()
	if status.Code(err) != want {
		t.Fatalf("got %v, want code %v", err, want)
	}
}

func TestHostAgentDialHandsBothSidesTheSameStream(t *testing.T) {
	h := newHostAgentHarness(t)
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()

	stream := h.listen(ctx)
	if v := h.fetch().Status.AgentVersion; v != "1.2.3" {
		t.Fatalf("agent version %q", v)
	}

	resp, err := h.api().Dial(h.asDialer(ctx), &hpb.DialRequest{Namespace: "lab", Name: "mac-lab-07"})
	if err != nil {
		t.Fatal(err)
	}
	got, err := stream.Recv()
	if err != nil {
		t.Fatal(err)
	}
	if got.RouterToken != resp.RouterToken || got.RouterEndpoint != resp.RouterEndpoint {
		t.Fatalf("agent got %v, provisioner got %v", got, resp)
	}
	if resp.RouterEndpoint != "router-b.example.com:443" {
		t.Fatalf("router %q, want the one matching the agent's labels", resp.RouterEndpoint)
	}

	claims := &jwt.RegisteredClaims{}
	if _, err := jwt.ParseWithClaims(resp.RouterToken, claims,
		func(*jwt.Token) (any, error) { return []byte(testRouterKey), nil },
		jwt.WithAudience("https://jumpstarter.dev/router"),
		jwt.WithIssuer("https://jumpstarter.dev/stream"),
	); err != nil {
		t.Fatalf("router would reject the token: %v", err)
	}
	if life := claims.ExpiresAt.Sub(claims.IssuedAt.Time); life != hostAgentStreamTokenLifetime {
		t.Fatalf("token lifetime %v", life)
	}
}

func TestHostAgentDialUnavailableWithoutListener(t *testing.T) {
	h := newHostAgentHarness(t)
	_, err := h.api().Dial(h.asDialer(context.Background()), &hpb.DialRequest{})
	requireCode(t, err, codes.Unavailable)
}

func TestHostAgentCredentialsAreNotInterchangeable(t *testing.T) {
	h := newHostAgentHarness(t)
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	h.listen(ctx)

	// The agent's own token cannot dial.
	_, err := h.api().Dial(h.as(ctx, "HostAgentDialer", h.agent.InternalSubject()), &hpb.DialRequest{})
	requireCode(t, err, codes.PermissionDenied)

	// A dial token cannot act as the agent.
	_, err = h.api().ReportStatus(h.as(ctx, "HostAgent", h.agent.DialSubject()), &hpb.ReportStatusRequest{})
	requireCode(t, err, codes.PermissionDenied)
	s, err := h.api().Listen(h.as(ctx, "HostAgent", h.agent.DialSubject()), &hpb.ListenRequest{})
	if err == nil {
		_, err = s.Recv()
	}
	requireCode(t, err, codes.PermissionDenied)

	// Dial accepts only the dialer kind, whatever the token.
	_, err = h.api().Dial(h.as(ctx, "HostAgent", h.agent.InternalSubject()), &hpb.DialRequest{})
	requireCode(t, err, codes.InvalidArgument)
}

func TestHostAgentDialCredentialIsScopedToItsAgent(t *testing.T) {
	h := newHostAgentHarness(t)
	_, err := h.api().Dial(h.asDialer(context.Background()), &hpb.DialRequest{Namespace: "lab", Name: "other-host"})
	requireCode(t, err, codes.PermissionDenied)
}

func TestHostAgentRecreatedObjectRevokesOldTokens(t *testing.T) {
	h := newHostAgentHarness(t)
	oldDial := h.agent.DialSubject()
	oldAgent := h.agent.InternalSubject()

	// Delete and recreate under the same name: a new UID.
	ctx := context.Background()
	if err := h.client.Delete(ctx, h.agent); err != nil {
		t.Fatal(err)
	}
	fresh := h.agent.DeepCopy()
	fresh.ResourceVersion = ""
	fresh.UID = types.UID("uid-2")
	if err := h.client.Create(ctx, fresh); err != nil {
		t.Fatal(err)
	}

	_, err := h.api().Dial(h.as(ctx, "HostAgentDialer", oldDial), &hpb.DialRequest{})
	requireCode(t, err, codes.PermissionDenied)
	_, err = h.api().ReportStatus(h.as(ctx, "HostAgent", oldAgent), &hpb.ReportStatusRequest{})
	requireCode(t, err, codes.PermissionDenied)
}

func TestHostAgentReportStatus(t *testing.T) {
	h := newHostAgentHarness(t)
	_, err := h.api().ReportStatus(h.asAgent(context.Background()), &hpb.ReportStatusRequest{
		AgentVersion: "1.2.3",
		Os:           "macos",
		Arch:         "aarch64",
		Uid:          501,
		BaseDir:      "/Users/jumpstarter/instances",
		Cpus:         24,
		MemoryBytes:  128 << 30,
		Instances:    []string{"a", "b"},
	})
	if err != nil {
		t.Fatal(err)
	}
	st := h.fetch().Status
	if st.OS != "macos" || st.Arch != "aarch64" || st.UID == nil || *st.UID != 501 ||
		st.BaseDir != "/Users/jumpstarter/instances" || st.CPUs != 24 ||
		st.Memory == nil || st.Memory.String() != "128Gi" ||
		len(st.Instances) != 2 || st.LastSeen == nil {
		t.Fatalf("status %+v", st)
	}
	if st.Conditions != nil {
		t.Fatal("ReportStatus must not claim the agent is connected")
	}
}

func TestHostAgentReconnectReplacesStream(t *testing.T) {
	h := newHostAgentHarness(t)
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()

	first := h.listen(ctx)
	second := h.listen(ctx)

	// The older stream ends.
	if _, err := first.Recv(); err == nil {
		t.Fatal("first stream still open")
	}
	// The newer one receives sessions, and the agent stays connected.
	resp, err := h.api().Dial(h.asDialer(ctx), &hpb.DialRequest{})
	if err != nil {
		t.Fatal(err)
	}
	got, err := second.Recv()
	if err != nil || got.RouterToken != resp.RouterToken {
		t.Fatalf("second stream: %v %v", got, err)
	}
	if !h.fetch().IsConnected() {
		t.Fatal("superseded stream marked the agent disconnected")
	}
}

func TestHostAgentDisconnectClearsConnected(t *testing.T) {
	h := newHostAgentHarness(t)
	ctx, cancel := context.WithCancel(context.Background())
	h.listen(ctx)
	cancel()
	h.eventually(func() bool { return !h.fetch().IsConnected() }, "agent to be marked disconnected")

	_, err := h.api().Dial(h.asDialer(context.Background()), &hpb.DialRequest{})
	requireCode(t, err, codes.Unavailable)
}
