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
	"cmp"
	"context"
	"fmt"
	"maps"
	"os"
	"slices"
	"sync"
	"time"

	"github.com/golang-jwt/jwt/v5"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"k8s.io/apimachinery/pkg/api/meta"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	k8suuid "k8s.io/apimachinery/pkg/util/uuid"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/log"

	jumpstarterdevv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/v1alpha1"
	"github.com/jumpstarter-dev/jumpstarter/controller/internal/config"
	hpb "github.com/jumpstarter-dev/jumpstarter/controller/internal/protocol/jumpstarter/hostagent/v1"
	"github.com/jumpstarter-dev/jumpstarter/controller/internal/service/auth"
)

// hostAgentStreamTokenLifetime bounds how long a session's router token can
// be used to join the stream. The router checks expiry only when a stream is
// opened, so a short lifetime limits a leaked token without limiting how long
// a session runs.
const hostAgentStreamTokenLifetime = 2 * time.Minute

// HostAgentService implements jumpstarter.hostagent.v1.HostAgentService
// (JEP-0021). It is served on the controller's gRPC listener.
//
// A host agent holds a Listen stream; a provisioner holding the agent's dial
// credential calls Dial, and both are handed the same router stream, on
// which they run one jumpstarter-exec NDJSON session. The controller only
// signals; session data flows through the router.
type HostAgentService struct {
	hpb.UnimplementedHostAgentServiceServer

	Client client.Client
	Auth   *auth.Auth
	Router config.Router

	// now is overridable in tests.
	now func() time.Time

	mu     sync.Mutex
	queues map[string]*hostAgentQueue
}

type hostAgentQueue struct {
	ch   chan *hpb.ListenResponse
	done chan struct{}
	once sync.Once
}

func (q *hostAgentQueue) close() {
	q.once.Do(func() { close(q.done) })
}

func (s *HostAgentService) clock() time.Time {
	if s.now != nil {
		return s.now()
	}
	return time.Now()
}

func hostAgentKey(namespace, name string) string {
	return namespace + "/" + name
}

// Listen holds the agent's signalling stream. A newer Listen for the same
// agent replaces an older one.
func (s *HostAgentService) Listen(req *hpb.ListenRequest, stream hpb.HostAgentService_ListenServer) error {
	ctx := stream.Context()
	agent, err := s.Auth.VerifyHostAgent(ctx)
	if err != nil {
		return err
	}
	logger := log.FromContext(ctx).WithValues("hostagent", agent.Name, "namespace", agent.Namespace)
	key := hostAgentKey(agent.Namespace, agent.Name)

	q := &hostAgentQueue{ch: make(chan *hpb.ListenResponse, 8), done: make(chan struct{})}
	s.mu.Lock()
	if s.queues == nil {
		s.queues = map[string]*hostAgentQueue{}
	}
	if old, ok := s.queues[key]; ok {
		logger.Info("host agent reconnected; replacing its previous stream")
		old.close()
	}
	s.queues[key] = q
	s.mu.Unlock()

	if err := s.setConnected(ctx, agent, true, req.GetAgentVersion()); err != nil {
		logger.Error(err, "unable to mark host agent connected")
	}
	logger.Info("host agent connected", "version", req.GetAgentVersion())

	defer func() {
		s.mu.Lock()
		current := s.queues[key] == q
		if current {
			delete(s.queues, key)
		}
		q.close()
		s.mu.Unlock()
		if !current {
			return
		}
		// The stream's context is done; record the disconnect with a fresh one.
		dctx, cancel := context.WithTimeout(context.WithoutCancel(ctx), 10*time.Second)
		defer cancel()
		if err := s.setConnected(dctx, agent, false, ""); err != nil {
			logger.Error(err, "unable to mark host agent disconnected")
		}
		logger.Info("host agent disconnected")
	}()

	for {
		select {
		case <-ctx.Done():
			return nil
		case <-q.done:
			// Superseded: deliver anything already queued, then leave.
			for {
				select {
				case msg := <-q.ch:
					if err := stream.Send(msg); err != nil {
						return err
					}
				default:
					return nil
				}
			}
		case msg := <-q.ch:
			if err := stream.Send(msg); err != nil {
				return err
			}
		}
	}
}

// ReportStatus records what the agent reports about its host.
func (s *HostAgentService) ReportStatus(
	ctx context.Context,
	req *hpb.ReportStatusRequest,
) (*hpb.ReportStatusResponse, error) {
	agent, err := s.Auth.VerifyHostAgent(ctx)
	if err != nil {
		return nil, err
	}

	original := client.MergeFrom(agent.DeepCopy())
	st := &agent.Status
	st.AgentVersion = req.GetAgentVersion()
	st.OS = req.GetOs()
	st.Arch = req.GetArch()
	uid := req.GetUid()
	st.UID = &uid
	st.BaseDir = req.GetBaseDir()
	st.CPUs = int32(min(req.GetCpus(), uint32(1<<31-1)))
	if mem := req.GetMemoryBytes(); mem > 0 && mem <= 1<<63-1 {
		st.Memory = resource.NewQuantity(int64(mem), resource.BinarySI)
	} else {
		st.Memory = nil
	}
	st.Instances = slices.Clone(req.GetInstances())
	st.LastSeen = &metav1.Time{Time: s.clock()}

	if err := s.Client.Status().Patch(ctx, agent, original); err != nil {
		log.FromContext(ctx).Error(err, "unable to record host agent status", "hostagent", agent.Name)
		return nil, status.Errorf(codes.Internal, "unable to record host agent status")
	}
	return &hpb.ReportStatusResponse{}, nil
}

// Dial opens one session to a connected agent. The caller presents the
// agent's dial credential (kind HostAgentDialer), which names the agent.
func (s *HostAgentService) Dial(ctx context.Context, req *hpb.DialRequest) (*hpb.DialResponse, error) {
	agent, err := s.Auth.VerifyHostAgentDialer(ctx)
	if err != nil {
		return nil, err
	}
	if (req.GetNamespace() != "" && req.GetNamespace() != agent.Namespace) ||
		(req.GetName() != "" && req.GetName() != agent.Name) {
		return nil, status.Errorf(codes.PermissionDenied,
			"dial credential is for host agent %s/%s", agent.Namespace, agent.Name)
	}
	logger := log.FromContext(ctx).WithValues("hostagent", agent.Name, "namespace", agent.Namespace)

	router, err := pickRouter(s.Router, agent.Labels)
	if err != nil {
		return nil, err
	}
	token, err := signStreamToken(s.clock(), hostAgentStreamTokenLifetime)
	if err != nil {
		logger.Error(err, "unable to sign stream token")
		return nil, status.Errorf(codes.Internal, "unable to sign token")
	}
	msg := &hpb.ListenResponse{RouterEndpoint: router.Endpoint, RouterToken: token}

	s.mu.Lock()
	q, ok := s.queues[hostAgentKey(agent.Namespace, agent.Name)]
	if ok {
		select {
		case q.ch <- msg:
		default:
			ok = false
			err = status.Errorf(codes.ResourceExhausted,
				"host agent %s/%s has too many pending sessions", agent.Namespace, agent.Name)
		}
	} else {
		err = status.Errorf(codes.Unavailable,
			"host agent %s/%s is not connected", agent.Namespace, agent.Name)
	}
	s.mu.Unlock()
	if !ok {
		return nil, err
	}

	logger.V(1).Info("host agent session assigned", "router", router.Endpoint)
	return &hpb.DialResponse{RouterEndpoint: router.Endpoint, RouterToken: token}, nil
}

// setConnected updates the Connected condition and LastSeen.
func (s *HostAgentService) setConnected(
	ctx context.Context,
	agent *jumpstarterdevv1alpha1.HostAgent,
	connected bool,
	version string,
) error {
	var fresh jumpstarterdevv1alpha1.HostAgent
	if err := s.Client.Get(ctx, client.ObjectKeyFromObject(agent), &fresh); err != nil {
		return err
	}
	original := client.MergeFrom(fresh.DeepCopy())
	cond := metav1.Condition{
		Type:               string(jumpstarterdevv1alpha1.HostAgentConditionTypeConnected),
		Status:             metav1.ConditionFalse,
		Reason:             "Disconnected",
		Message:            "The agent has no stream to the controller",
		ObservedGeneration: fresh.Generation,
	}
	if connected {
		cond.Status = metav1.ConditionTrue
		cond.Reason = "Listening"
		cond.Message = "The agent holds a stream to the controller"
	}
	meta.SetStatusCondition(&fresh.Status.Conditions, cond)
	fresh.Status.LastSeen = &metav1.Time{Time: s.clock()}
	if version != "" {
		fresh.Status.AgentVersion = version
	}
	return s.Client.Status().Patch(ctx, &fresh, original)
}

// pickRouter chooses the router whose labels best match target, as Dial does
// for exporters.
func pickRouter(routers config.Router, target map[string]string) (config.RouterEntry, error) {
	candidates := slices.Collect(maps.Values(routers))
	if len(candidates) == 0 {
		return config.RouterEntry{}, status.Errorf(codes.Unavailable, "no router available")
	}
	slices.SortStableFunc(candidates, func(a, b config.RouterEntry) int {
		if c := -cmp.Compare(MatchLabels(a.Labels, target), MatchLabels(b.Labels, target)); c != 0 {
			return c
		}
		return cmp.Compare(a.Endpoint, b.Endpoint)
	})
	return candidates[0], nil
}

// signStreamToken mints a router stream token like the one Dial issues for
// exporters, with the given lifetime.
func signStreamToken(now time.Time, lifetime time.Duration) (string, error) {
	key := os.Getenv("ROUTER_KEY")
	if key == "" {
		return "", fmt.Errorf("ROUTER_KEY is not set")
	}
	stream := k8suuid.NewUUID()
	return jwt.NewWithClaims(jwt.SigningMethodHS256, jwt.RegisteredClaims{
		Issuer:    "https://jumpstarter.dev/stream",
		Subject:   string(stream),
		Audience:  []string{"https://jumpstarter.dev/router"},
		ExpiresAt: jwt.NewNumericDate(now.Add(lifetime)),
		NotBefore: jwt.NewNumericDate(now),
		IssuedAt:  jwt.NewNumericDate(now),
		ID:        string(k8suuid.NewUUID()),
	}).SignedString([]byte(key))
}
