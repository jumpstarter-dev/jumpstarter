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
	"cmp"
	"context"
	"crypto/tls"
	"errors"
	"fmt"
	"math"
	"net/http"
	"slices"
	"strings"
	"sync"
	"sync/atomic"
	"time"
	"unicode/utf8"

	gwruntime "github.com/grpc-ecosystem/grpc-gateway/v2/runtime"

	"github.com/go-logr/logr"
	"github.com/google/uuid"
	"github.com/grpc-ecosystem/go-grpc-middleware/v2/interceptors/recovery"
	"github.com/jumpstarter-dev/jumpstarter/controller/internal/authentication"
	"github.com/jumpstarter-dev/jumpstarter/controller/internal/authorization"
	"github.com/jumpstarter-dev/jumpstarter/controller/internal/config"
	jlog "github.com/jumpstarter-dev/jumpstarter/controller/internal/log"
	"github.com/jumpstarter-dev/jumpstarter/controller/internal/oidc"
	cpb "github.com/jumpstarter-dev/jumpstarter/controller/internal/protocol/jumpstarter/client/v1"
	pb "github.com/jumpstarter-dev/jumpstarter/controller/internal/protocol/jumpstarter/v1"
	"github.com/jumpstarter-dev/jumpstarter/controller/internal/service/auth"
	clientsvcv1 "github.com/jumpstarter-dev/jumpstarter/controller/internal/service/client/v1"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/health"
	healthpb "google.golang.org/grpc/health/grpc_health_v1"
	"google.golang.org/grpc/reflection"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/types/known/durationpb"
	"google.golang.org/protobuf/types/known/timestamppb"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/fields"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/types"
	k8suuid "k8s.io/apimachinery/pkg/util/uuid"
	"k8s.io/apimachinery/pkg/watch"
	"k8s.io/apiserver/pkg/authorization/authorizer"
	"k8s.io/client-go/tools/record"
	"k8s.io/client-go/util/retry"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/log"

	jumpstarterdevv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/v1alpha1"
	"github.com/jumpstarter-dev/jumpstarter/controller/internal/controller"
	"google.golang.org/protobuf/proto"
)

// ControllerService exposes a gRPC service
type ControllerService struct {
	pb.UnimplementedControllerServiceServer
	Client           client.WithWatch
	Scheme           *runtime.Scheme
	Authn            authentication.ContextAuthenticator
	Authz            authorizer.Authorizer
	Attr             authorization.ContextAttributesGetter
	ServerOptions    []grpc.ServerOption
	Router           config.Router
	LeasePolicy      *config.LeasePolicy
	HiddenLabels     *config.HiddenLabels
	DeprecatedLabels *config.DeprecatedLabels
	Recorder         record.EventRecorder
	Signer           *oidc.Signer
	TelemetryConfig  *config.Telemetry
	LegacyTokens     *authentication.StoredTokenAuthenticator
	// StatusHeartbeatInterval defaults to 10 seconds.
	StatusHeartbeatInterval time.Duration
	// ForwardSetupPollInterval is the first interval of the poll that Listen
	// uses, in addition to the notification of ReportStatus, to see that the
	// beforeLease hook of an exporter is complete and send its forward setups.
	// Each poll doubles the interval, to a maximum of 15 seconds. It defaults
	// to 1 second.
	ForwardSetupPollInterval time.Duration
	// exporterStatusChanges tells the Listen streams of an exporter that
	// ReportStatus wrote a new status for it.
	exporterStatusChanges exporterStatusNotifier
	listenQueues          sync.Map
	leaseLocks            sync.Map
	authOnce              sync.Once
	auth                  *auth.Auth
}

type listenQueue struct {
	ch        chan *pb.ListenResponse // buffered channel for router tokens
	done      chan struct{}           // closed when this queue is superseded or the listener exits
	closeOnce sync.Once               // prevents double-close panic on done
}

func (q *listenQueue) closeDone() {
	q.closeOnce.Do(func() { close(q.done) })
}

// leaseLock is a reference-counted mutex for a single lease. It lives in the
// leaseLocks sync.Map and is cleaned up when all goroutines release it.
type leaseLock struct {
	mu   sync.Mutex
	refs int32 // active users; cleaned up via CompareAndDelete when it hits 0
}

// acquireLeaseLock returns the per-lease mutex, creating one if needed.
// The caller MUST call releaseLeaseLock when done.
func (s *ControllerService) acquireLeaseLock(leaseName string) *sync.Mutex {
	for {
		v, loaded := s.leaseLocks.LoadOrStore(leaseName, &leaseLock{refs: 1})
		ll := v.(*leaseLock)
		if !loaded {
			return &ll.mu
		}
		newRefs := atomic.AddInt32(&ll.refs, 1)
		if newRefs <= 1 {
			// refs was 0 before our increment: a concurrent releaseLeaseLock
			// is tearing this entry down. Back out and retry so we don't end
			// up with a stale mutex that's no longer in the map.
			atomic.AddInt32(&ll.refs, -1)
			continue
		}
		return &ll.mu
	}
}

// releaseLeaseLock decrements the reference count for a lease's lock. When the
// last reference is released (refs hits 0), the entry is removed from the map
// via CompareAndDelete, which is safe against a concurrent acquireLeaseLock
// that may have already stored a new entry for the same key.
func (s *ControllerService) releaseLeaseLock(leaseName string) {
	v, ok := s.leaseLocks.Load(leaseName)
	if !ok {
		return
	}
	ll := v.(*leaseLock)
	if atomic.AddInt32(&ll.refs, -1) == 0 {
		s.leaseLocks.CompareAndDelete(leaseName, ll)
	}
}

// listenQueueKey is the key of the listen queue, and of its lock, for one
// exporter of a lease. A member-form lease has one listener for each bound
// member, so the lease name alone does not identify a queue. Object names
// cannot contain "/".
func listenQueueKey(leaseName, exporterName string) string {
	return leaseName + "/" + exporterName
}

// swapListenQueue atomically replaces the listen queue for a lease and signals
// the previous queue to stop. The per-lease lock serializes this with
// sendToListener so that Dial never sends a token to a superseded queue.
// Listen and Dial pass a listenQueueKey as leaseName.
func (s *ControllerService) swapListenQueue(leaseName string, newQueue *listenQueue) {
	mu := s.acquireLeaseLock(leaseName)
	mu.Lock()
	old, loaded := s.listenQueues.Swap(leaseName, newQueue)
	if loaded {
		old.(*listenQueue).closeDone()
	}
	mu.Unlock()
	s.releaseLeaseLock(leaseName)
}

// sendToListener delivers a router token to the active listener for a lease.
// Called by Dial() to pass the (endpoint, token) pair to the exporter's
// Listen() goroutine so both sides can connect to the router.
//
// The per-lease mutex guarantees that the queue loaded here cannot be
// superseded between the Load and the channel send, eliminating the TOCTOU
// race where Dial loads a queue reference, a reconnecting Listen swaps in a
// new queue, and Dial sends to the old (now dead) queue.
//
// The send is non-blocking: if the channel buffer is full, we return
// ResourceExhausted immediately rather than blocking while holding the mutex
// (which would prevent a reconnecting Listen from swapping the queue,
// causing a deadlock chain).
func (s *ControllerService) sendToListener(_ context.Context, leaseName string, response *pb.ListenResponse) error {
	mu := s.acquireLeaseLock(leaseName)
	defer s.releaseLeaseLock(leaseName)
	mu.Lock()
	defer mu.Unlock()
	v, ok := s.listenQueues.Load(leaseName)
	if !ok {
		return status.Errorf(codes.Unavailable, "exporter is not listening on lease %s", leaseName)
	}
	q := v.(*listenQueue)
	// Reject if this queue was already superseded (done channel closed).
	select {
	case <-q.done:
		return status.Errorf(codes.Unavailable, "exporter is not listening on lease %s", leaseName)
	default:
	}
	// Non-blocking send: avoids holding the mutex while waiting for the
	// listener to drain the buffer.
	select {
	case q.ch <- response:
		return nil
	default:
		return status.Errorf(codes.ResourceExhausted, "listener buffer full on lease %s", leaseName)
	}
}

const defaultMaxTags int32 = 10

func (s *ControllerService) effectiveMaxTags() int32 {
	if s.LeasePolicy != nil && s.LeasePolicy.MaxTags > 0 {
		return s.LeasePolicy.MaxTags
	}
	return defaultMaxTags
}

func (s *ControllerService) effectiveHiddenLabelKeys() []string {
	if s.HiddenLabels != nil {
		return s.HiddenLabels.Keys
	}
	return nil
}

func (s *ControllerService) effectiveDeprecatedLabelKeys() map[string]string {
	if s.DeprecatedLabels != nil {
		return s.DeprecatedLabels.Keys
	}
	return nil
}

type wrappedStream struct {
	grpc.ServerStream
}

func (w *wrappedStream) Context() context.Context {
	return jlog.LogContext(w.ServerStream.Context())
}

// getAuth lazily builds the shared *auth.Auth from the service's immutable
// dependencies on first use. Lazy init (rather than init in Start) keeps bare
// &ControllerService{...} construction working, which tests rely on to call
// RPC methods without Start; sync.Once makes the first concurrent RPCs safe.
func (s *ControllerService) getAuth() *auth.Auth {
	s.authOnce.Do(func() {
		s.auth = auth.NewAuth(s.Client, s.Authn, s.Authz, s.Attr)
	})
	return s.auth
}

// authenticateClient and authenticateExporter delegate to the auth package,
// which owns auth-failure logging (with peer address) for all services.

func (s *ControllerService) authenticateClient(ctx context.Context) (*jumpstarterdevv1alpha1.Client, error) {
	return s.getAuth().VerifyClient(ctx)
}

func (s *ControllerService) authenticateExporter(ctx context.Context) (*jumpstarterdevv1alpha1.Exporter, error) {
	return s.getAuth().VerifyExporter(ctx)
}

// Record credentials only on fresh authentication, never on stream heartbeats.
func (s *ControllerService) recordExporterCredential(ctx context.Context, exporter *jumpstarterdevv1alpha1.Exporter) error {
	credential, err := authentication.BearerTokenFromContext(ctx)
	if err != nil {
		return err
	}
	hash := controller.TokenHash(credential)
	if exporter.Annotations[controller.AuthenticatedTokenHashAnnotation] == hash {
		return nil
	}
	original := client.MergeFrom(exporter.DeepCopy())
	if exporter.Annotations == nil {
		exporter.Annotations = map[string]string{}
	}
	exporter.Annotations[controller.AuthenticatedTokenHashAnnotation] = hash
	if err := s.Client.Patch(ctx, exporter, original); err != nil {
		log.FromContext(ctx).Error(err, "unable to record exporter credential", "exporter", exporter.Name, "namespace", exporter.Namespace)
		return status.Errorf(codes.Internal, "unable to record exporter credential: %s", err)
	}
	return nil
}

func (s *ControllerService) Register(ctx context.Context, req *pb.RegisterRequest) (*pb.RegisterResponse, error) {
	logger := log.FromContext(ctx)

	exporter, err := s.authenticateExporter(ctx)
	if err != nil {
		return nil, err
	}

	if err := s.recordExporterCredential(ctx, exporter); err != nil {
		return nil, err
	}

	logger = logger.WithValues("exporter", exporter.Name)

	logger.Info("Registering exporter")

	// A registration with a port that the controller cannot accept changes
	// nothing.
	devices, err := devicesFromReports(req.Reports)
	if err != nil {
		logger.Info("Rejected registration", "reason", err.Error())
		return nil, err
	}

	original := client.MergeFrom(exporter.DeepCopy())

	if exporter.Labels == nil {
		exporter.Labels = make(map[string]string)
	}

	for k := range exporter.Labels {
		if strings.HasPrefix(k, "jumpstarter.dev/") {
			delete(exporter.Labels, k)
		}
	}

	for k, v := range req.Labels {
		if strings.HasPrefix(k, "jumpstarter.dev/") {
			exporter.Labels[k] = v
		}
	}

	if err := s.Client.Patch(ctx, exporter, original); err != nil {
		logger.Error(err, "unable to update exporter")
		return nil, status.Errorf(codes.Internal, "unable to update exporter: %s", err)
	}

	original = client.MergeFrom(exporter.DeepCopy())

	exporter.Status.Devices = devices
	// Set on every registration. An exporter replaced by a version that does not
	// record its lease hooks drops the record: it is not held by it, and a later
	// upgrade does not act on hooks it never saw.
	exporter.Status.RecordsLeaseHooks = req.GetRecordsLeaseHooks()
	if !exporter.Status.RecordsLeaseHooks {
		exporter.Status.LeaseHooks = nil
	}

	if err := s.Client.Status().Patch(ctx, exporter, original); err != nil {
		logger.Error(err, "unable to update exporter status")
		return nil, status.Errorf(codes.Internal, "unable to update exporter status: %s", err)
	}

	return &pb.RegisterResponse{
		Uuid: string(exporter.UID),
	}, nil
}

// GetServiceEndpoints returns optional service endpoints (e.g. telemetry) for the caller to discover.
// Exporters call this after registration to find the telemetry service.
// An empty list means no optional services are deployed.
func (s *ControllerService) GetServiceEndpoints(
	ctx context.Context,
	req *pb.GetServiceEndpointsRequest,
) (*pb.GetServiceEndpointsResponse, error) {
	// Require a valid exporter or client token — endpoint discovery is not public.
	var subject string
	if exporter, err := s.authenticateExporter(ctx); err == nil {
		subject = exporter.InternalSubject()
	} else if jclient, err2 := s.authenticateClient(ctx); err2 == nil {
		subject = jclient.InternalSubject()
	} else {
		return nil, err
	}

	resp := &pb.GetServiceEndpointsResponse{}

	if s.TelemetryConfig != nil && s.TelemetryConfig.Enabled {
		// Endpoint is resolved at config-load time (ConfigMap value or GRPC_TELEMETRY_ENDPOINT
		// env var fallback), so TelemetryConfig.Endpoint is always the complete value here.
		if s.TelemetryConfig.Endpoint == "" {
			return nil, status.Error(codes.FailedPrecondition, "telemetry is enabled but no endpoint is configured; set telemetry.endpoint in the ConfigMap or GRPC_TELEMETRY_ENDPOINT on the controller pod")
		}
		// Telemetry accepts nothing else, so the endpoint is useless without a token.
		// An error, not an empty response: callers stop renewing when told
		// telemetry is disabled.
		token, expiry, err := s.telemetryToken(ctx, subject)
		if err != nil {
			log.FromContext(ctx).Error(err, "unable to issue telemetry token")
			return nil, status.Error(codes.Internal, "unable to issue telemetry token")
		}
		resp.TelemetryEndpoints = append(resp.TelemetryEndpoints, &pb.TelemetryEndpoint{
			Endpoint:    s.TelemetryConfig.Endpoint,
			Certificate: s.TelemetryConfig.Certificate,
			MinSeverity: cmp.Or(s.TelemetryConfig.Logging.Filter.MinSeverity, "info"),
			Token:       token,
			TokenExpiry: timestamppb.New(expiry),
		})
	}

	return resp, nil
}

// telemetryTokenLifetime bounds a telemetry token. Callers renew it through
// GetServiceEndpoints, which re-checks their credential.
const telemetryTokenLifetime = time.Hour

// telemetryToken signs a token for TelemetryService calls that names the
// authenticated exporter or client by its internal subject. Telemetry has no
// Kubernetes API access, so it cannot map an external OIDC user to an Exporter
// or Client; the controller has already done that here. The token never
// outlives the credential that requested it.
func (s *ControllerService) telemetryToken(ctx context.Context, subject string) (string, time.Time, error) {
	if s.Signer == nil {
		return "", time.Time{}, errors.New("token signer not configured")
	}
	credential, err := authentication.BearerTokenFromContext(ctx)
	if err != nil {
		return "", time.Time{}, err
	}
	// JWT exp has whole-second precision; report the expiry the token carries.
	expiry := time.Now().Add(telemetryTokenLifetime).Truncate(time.Second)
	// The authenticator has verified the credential, so its exp can be read
	// unverified. Credentials without exp only get the lifetime bound.
	credentialExpiry, err := s.Signer.TokenExpiry(credential)
	if err != nil {
		return "", time.Time{}, fmt.Errorf("read credential expiry: %w", err)
	}
	if !credentialExpiry.IsZero() && credentialExpiry.Before(expiry) {
		expiry = credentialExpiry
	}
	token, err := s.Signer.WithAudience(oidc.TelemetryAudience).TokenWithExpiry(subject, expiry)
	if err != nil {
		return "", time.Time{}, err
	}
	return token, expiry, nil
}

// RotateToken signs a new token for the authenticated exporter, updates the
// corresponding Secret in Kubernetes, and returns the new token and its expiry.
func (s *ControllerService) RotateToken(
	ctx context.Context,
	req *pb.RotateTokenRequest,
) (*pb.RotateTokenResponse, error) {
	exporter, err := s.authenticateExporter(ctx)
	if err != nil {
		return nil, err
	}

	logger := log.FromContext(ctx).WithValues(
		"exporter", exporter.Name,
		"namespace", exporter.Namespace,
		"operation", "rotate_token",
	)
	resp, err := s.rotateExporterToken(ctx, exporter)
	switch code := status.Code(err); code {
	case codes.OK:
		logger.Info("token rotated", "result", "success")
	case codes.PermissionDenied, codes.Aborted:
		logger.Info("token rotation rejected", "result", "rejected", "code", code.String(), "reason", status.Convert(err).Message())
	default:
		logger.Error(err, "token rotation failed", "result", "error", "code", code.String())
	}
	return resp, err
}

func (s *ControllerService) rotateExporterToken(
	ctx context.Context,
	exporter *jumpstarterdevv1alpha1.Exporter,
) (*pb.RotateTokenResponse, error) {
	if s.Signer == nil {
		return nil, status.Errorf(codes.FailedPrecondition, "token signer not configured")
	}

	credential, err := authentication.BearerTokenFromContext(ctx)
	if err != nil {
		return nil, err
	}
	subject, err := s.Signer.ParseSubject(credential)
	if err != nil && s.LegacyTokens != nil {
		secret, claims, matchErr := s.LegacyTokens.Match(ctx, credential)
		if matchErr != nil {
			return nil, status.Errorf(codes.Unavailable, "read migration credential: %v", matchErr)
		}
		if secret != nil && claims.Subject == exporter.InternalSubject() {
			// A migration can happen before the normal renewal window. Return
			// the reconciler's replacement without rotating it again on retries.
			replacement := string(secret.Data[controller.TokenKey])
			newSubject, validateErr := s.Signer.ParseSubject(replacement)
			if validateErr != nil || newSubject != exporter.InternalSubject() {
				return nil, status.Error(codes.Unavailable, "replacement credential is not ready; retry after reconciliation")
			}
			expiresAt, expiryErr := s.Signer.TokenExpiry(replacement)
			if expiryErr != nil {
				return nil, status.Error(codes.Internal, "invalid replacement credential expiry")
			}
			return &pb.RotateTokenResponse{Token: replacement, Expiry: timestamppb.New(expiresAt)}, nil
		}
	}
	if err != nil || subject != exporter.InternalSubject() {
		return nil, status.Error(codes.PermissionDenied, "only internal exporter tokens can be rotated")
	}

	token, expiry, err := auth.RotateExporterCredential(ctx, s.Client, s.Signer, client.ObjectKey{
		Namespace: exporter.Namespace,
		Name:      exporter.CredentialSecretName(),
	}, exporter.InternalSubject(), credential)
	if err != nil {
		if errors.Is(err, auth.ErrExporterTokenLineage) && s.Recorder != nil {
			s.Recorder.Event(exporter, corev1.EventTypeWarning, "RotationDenied", "Token rotation denied: credential is outside the current or previous token lineage")
		}
		return nil, err
	}

	return &pb.RotateTokenResponse{
		Token:  token,
		Expiry: expiry,
	}, nil
}

func (s *ControllerService) Unregister(
	ctx context.Context,
	req *pb.UnregisterRequest,
) (
	*pb.UnregisterResponse,
	error,
) {
	logger := log.FromContext(ctx)

	exporter, err := s.authenticateExporter(ctx)
	if err != nil {
		return nil, err
	}

	logger = logger.WithValues("exporter", exporter.Name)

	original := client.MergeFrom(exporter.DeepCopy())
	exporter.Status.Devices = nil

	applyUnregisterStatus(exporter, req.GetReason())

	if err := s.Client.Status().Patch(ctx, exporter, original); err != nil {
		logger.Error(err, "unable to update exporter status")
		return nil, status.Errorf(codes.Internal, "unable to update exporter status: %s", err)
	}

	logger.Info("exporter unregistered, marked offline")

	return &pb.UnregisterResponse{}, nil
}

func (s *ControllerService) ReportStatus(
	ctx context.Context,
	req *pb.ReportStatusRequest,
) (*pb.ReportStatusResponse, error) {
	logger := log.FromContext(ctx)

	exporter, err := s.authenticateExporter(ctx)
	if err != nil {
		return nil, err
	}

	logger = logger.WithValues("exporter", exporter.Name)

	// Convert proto enum to CRD string value
	exporterStatus := protoStatusToString(req.Status)

	logger.Info("Exporter reporting status", "state", exporterStatus, "message", req.GetMessage())

	original := client.MergeFrom(exporter.DeepCopy())

	exporter.Status.ExporterStatusValue = exporterStatus
	exporter.Status.StatusMessage = req.GetMessage()
	// Also update LastSeen to keep the exporter marked as online
	exporter.Status.LastSeen = metav1.Now()

	// Sync the Online condition with the reported status for consistency
	// This ensures the deprecated Online boolean field stays consistent with ExporterStatusValue
	syncOnlineConditionWithStatus(exporter)

	if err := s.Client.Status().Patch(ctx, exporter, original); err != nil {
		logger.Error(err, "unable to update exporter status")
		return nil, status.Errorf(codes.Internal, "unable to update exporter status: %s", err)
	}

	// A Listen stream that waits for the beforeLease hook of this exporter
	// looks at the new status now (JEP-0016).
	s.exporterStatusChanges.notify(client.ObjectKeyFromObject(exporter))

	// Handle lease release request from exporter
	// This allows the exporter to signal that the lease should be released after
	// the afterLease hook completes, ensuring leases are always released even if
	// the client disconnects unexpectedly.
	if req.GetReleaseLease() {
		if err := s.handleExporterLeaseRelease(ctx, exporter); err != nil {
			logger.Error(err, "failed to release lease for exporter")
			// Don't fail the status report, just log the error
			// The client can still release the lease as a fallback
		}
	}

	return &pb.ReportStatusResponse{}, nil
}

// handleExporterLeaseRelease handles a lease release request from an exporter.
// This is called when the exporter sets release_lease=true in ReportStatus,
// typically after the afterLease hook completes.
func (s *ControllerService) handleExporterLeaseRelease(
	ctx context.Context,
	exporter *jumpstarterdevv1alpha1.Exporter,
) error {
	logger := log.FromContext(ctx)

	// Check if exporter has an active lease
	if exporter.Status.LeaseRef == nil {
		logger.Info("No active lease to release for exporter")
		return nil
	}

	// Get the lease
	var lease jumpstarterdevv1alpha1.Lease
	if err := s.Client.Get(ctx, types.NamespacedName{
		Namespace: exporter.Namespace,
		Name:      exporter.Status.LeaseRef.Name,
	}, &lease); err != nil {
		return fmt.Errorf("failed to get lease: %w", err)
	}

	logger = logger.WithValues(
		"lease", lease.Name,
		"namespace", lease.Namespace,
		"exporter", exporter.Name,
		"path", "ReportStatus",
	)

	if lease.IsMemberForm() {
		err := s.releaseMemberAsExporter(ctx, logger, &lease, exporter.Name)
		if errors.Is(err, errLeaseNotHeld) {
			return fmt.Errorf("lease %s is not held by exporter %s", lease.Name, exporter.Name)
		}
		return err
	}

	// Verify the lease is actually held by this exporter
	if lease.Status.ExporterRef == nil || lease.Status.ExporterRef.Name != exporter.Name {
		logger.Info("Lease release request rejected", "outcome", "rejected")
		return fmt.Errorf("lease %s is not held by exporter %s", lease.Name, exporter.Name)
	}

	// Check if lease is already ended or marked for release
	if lease.Status.Ended || lease.Spec.Release {
		outcome := "already_released"
		if lease.Status.Ended {
			outcome = "already_ended"
		}
		logger.Info("Lease release request is idempotent", "outcome", outcome)
		return nil
	}

	// Set the release flag to trigger lease end via the reconciler
	original := client.MergeFrom(lease.DeepCopy())
	lease.Spec.Release = true

	if err := s.Client.Patch(ctx, &lease, original); err != nil {
		return fmt.Errorf("failed to mark lease for release: %w", err)
	}

	logger.Info("Lease marked for release by exporter", "outcome", "newly_marked")

	return nil
}

// errLeaseNotHeld reports a release by an exporter that is not a member of the lease.
var errLeaseNotHeld = errors.New("lease is not held by exporter")

// releaseMemberAsExporter handles the release of a member-form lease by one of
// its exporters. The lease does not end: the member of that exporter becomes
// Lost, and the lease keeps its other members. The lease controller owns the
// rest of the lease status, and reacts to the Lost member by degrading the
// lease and taking it away from the exporter. It returns errLeaseNotHeld when
// the exporter is not a member of the lease.
func (s *ControllerService) releaseMemberAsExporter(
	ctx context.Context,
	logger logr.Logger,
	lease *jumpstarterdevv1alpha1.Lease,
	exporterName string,
) error {
	var changed bool
	var role, outcome string
	first := true
	err := retry.RetryOnConflict(retry.DefaultRetry, func() error {
		if !first {
			if err := s.Client.Get(ctx, client.ObjectKeyFromObject(lease), lease); err != nil {
				return err
			}
		}
		first = false
		changed = false

		member := lease.MemberStatusForExporter(exporterName,
			jumpstarterdevv1alpha1.LeaseMemberStateBound, jumpstarterdevv1alpha1.LeaseMemberStateLost)
		if member == nil {
			return errLeaseNotHeld
		}
		role = member.Name
		switch {
		case lease.Status.Ended:
			outcome = "already_ended"
			return nil
		case member.State == jumpstarterdevv1alpha1.LeaseMemberStateLost:
			outcome = "already_released"
			return nil
		}
		lease.MarkMemberLost(member.Name, jumpstarterdevv1alpha1.LeaseMemberReasonExporterReleased,
			fmt.Sprintf("exporter %s released the lease", exporterName))
		if err := s.Client.Status().Update(ctx, lease); err != nil {
			return err
		}
		changed = true
		return nil
	})
	if role != "" {
		logger = logger.WithValues("lease_member", role)
	}
	switch {
	case errors.Is(err, errLeaseNotHeld):
		logger.Info("Lease release request rejected", "outcome", "rejected")
		return err
	case err != nil:
		return fmt.Errorf("failed to mark lease member lost: %w", err)
	case !changed:
		logger.Info("Lease release request is idempotent", "outcome", outcome)
		return nil
	}
	logger.Info("Lease member marked lost by exporter", "outcome", "member_lost")
	return nil
}

// UpdateLeaseHooks records a lifecycle hook transition in the exporter's lease
// hook record (Status.LeaseHooks). Exporters call it before starting a hook and
// after it finishes, so the record outlives the exporter process.
func (s *ControllerService) UpdateLeaseHooks(
	ctx context.Context,
	req *pb.UpdateLeaseHooksRequest,
) (*pb.LeaseHooks, error) {
	logger := log.FromContext(ctx)

	exporter, err := s.authenticateExporter(ctx)
	if err != nil {
		return nil, err
	}

	logger = logger.WithValues("exporter", exporter.Name).WithValues("lease", req.GetLeaseName())

	// Validation reads the record, so patch with an optimistic lock and re-read
	// on conflict rather than overwrite a concurrent change.
	first := true
	err = retry.RetryOnConflict(retry.DefaultRetry, func() error {
		if !first {
			if err := s.Client.Get(ctx, client.ObjectKeyFromObject(exporter), exporter); err != nil {
				return err
			}
		}
		first = false
		lease, err := s.assignedLease(ctx, exporter)
		if err != nil {
			return err
		}
		assigned := leaseAssignment{}
		if lease != nil {
			assigned = leaseAssignment{uid: lease.UID, client: lease.Spec.ClientRef.Name}
		}
		original := client.MergeFromWithOptions(exporter.DeepCopy(), client.MergeFromWithOptimisticLock{})
		changed, err := applyLeaseHookUpdate(exporter, assigned, req, metav1.Now())
		if err != nil || !changed {
			return err
		}
		return s.Client.Status().Patch(ctx, exporter, original)
	})
	if err != nil {
		if _, ok := status.FromError(err); ok {
			logger.Info("Rejected lease hook update", "reason", err.Error())
			return nil, err
		}
		if apierrors.IsInvalid(err) {
			// Retrying the same update cannot succeed.
			logger.Info("Rejected invalid lease hook update", "reason", err.Error())
			return nil, status.Errorf(codes.InvalidArgument, "invalid lease hook update: %s", err)
		}
		logger.Error(err, "unable to update lease hooks")
		return nil, status.Errorf(codes.Internal, "unable to update lease hooks: %s", err)
	}

	// applyLeaseHookUpdate rejects a UID that does not match the assigned
	// lease, so the request UID is validated by the time this record is written.
	// The shipper queries `| json | lease_id="<uid>"`, so the record must carry
	// the UID alongside the human-readable lease name.
	logger.Info("Recorded lease hook state", "lease_id", req.GetLeaseUid(), "leaseHooks", exporter.Status.LeaseHooks)
	return exporter.Status.LeaseHooks.ToProtobuf(), nil
}

// maxLeaseHookMessageLength bounds the failure or skip reason stored for a hook,
// so a long hook error cannot make the Exporter object too large to store.
const maxLeaseHookMessageLength = 1024

// truncateUTF8 shortens s to at most n bytes without splitting a character.
func truncateUTF8(s string, n int) string {
	if len(s) <= n {
		return s
	}
	for n > 0 && !utf8.RuneStart(s[n]) {
		n--
	}
	return s[:n]
}

// parseLeaseHookUpdate validates an UpdateLeaseHooks request and returns the
// hook it updates ("beforeLease" or "afterLease") and the requested state.
func parseLeaseHookUpdate(
	req *pb.UpdateLeaseHooksRequest,
	now metav1.Time,
) (string, *jumpstarterdevv1alpha1.LeaseHookStatus, error) {
	if req.GetLeaseName() == "" {
		return "", nil, status.Error(codes.InvalidArgument, "lease name is required")
	}
	if req.GetLeaseUid() == "" {
		return "", nil, status.Error(codes.InvalidArgument, "lease UID is required")
	}
	var hookName string
	var update *pb.LeaseHookState
	switch hook := req.GetHook().(type) {
	case *pb.UpdateLeaseHooksRequest_BeforeLease:
		hookName, update = "beforeLease", hook.BeforeLease
	case *pb.UpdateLeaseHooksRequest_AfterLease:
		hookName, update = "afterLease", hook.AfterLease
	default:
		return "", nil, status.Error(codes.InvalidArgument, "hook is required")
	}
	phase, ok := jumpstarterdevv1alpha1.LeaseHookPhaseFromProto(update.GetPhase())
	if !ok {
		return "", nil, status.Errorf(codes.InvalidArgument, "invalid %s hook phase %s", hookName, update.GetPhase())
	}
	return hookName, &jumpstarterdevv1alpha1.LeaseHookStatus{
		Phase:              phase,
		OnFailure:          jumpstarterdevv1alpha1.LeaseHookFailureActionFromProto(update.GetOnFailure()),
		Message:            truncateUTF8(update.GetMessage(), maxLeaseHookMessageLength),
		Attempts:           int32(min(max(update.GetAttempts(), 1), math.MaxInt32)),
		LastTransitionTime: now,
	}, nil
}

// leaseAssignment identifies the lease assigned to an exporter: its UID ("" if
// none is assigned, or the lease has ended or no longer exists) and its client.
type leaseAssignment struct {
	uid    types.UID
	client string
}

// assignedLease returns the live lease whose assignment still matches the
// exporter. leaseRef is reconciled asynchronously and can refer to an ended or
// deleted lease, or to a name since reused by an unassigned lease or another exporter.
func (s *ControllerService) assignedLease(
	ctx context.Context,
	exporter *jumpstarterdevv1alpha1.Exporter,
) (*jumpstarterdevv1alpha1.Lease, error) {
	if exporter.Status.LeaseRef == nil {
		return nil, nil
	}
	var lease jumpstarterdevv1alpha1.Lease
	key := types.NamespacedName{Namespace: exporter.Namespace, Name: exporter.Status.LeaseRef.Name}
	if err := s.Client.Get(ctx, key, &lease); err != nil {
		return nil, client.IgnoreNotFound(err)
	}
	if lease.Status.Ended || !lease.HasBoundExporter(exporter.Name) {
		return nil, nil
	}
	return &lease, nil
}

// applyLeaseHookUpdate applies one hook transition to the exporter's lease hook
// record, returning whether it changed. Each hook moves from unset to Running
// (or straight to Skipped), and from Running to a finished phase of the same
// attempt. Running again with more attempts is a re-run after an exporter
// restart cut the hook off.
// Repeating the current state is accepted, so exporters can retry the call.
//
// A lease is identified by name and UID, since a name can be reused once the
// lease is deleted. assigned is the lease assigned to the exporter (with an
// empty UID if none is, or it no longer exists). No update is accepted for a
// lease once another lease is assigned to the exporter, including a newer lease
// with the same name: hooks of an old lease must not run on a board handed to
// its replacement. A beforeLease hook starts (or re-runs) only for the assigned
// lease, and a new lease starts a new record, which keeps the lease's client
// for hooks that run after the lease has ended. afterLease updates need
// beforeLease to have finished.
func applyLeaseHookUpdate(
	exporter *jumpstarterdevv1alpha1.Exporter,
	assigned leaseAssignment,
	req *pb.UpdateLeaseHooksRequest,
	now metav1.Time,
) (bool, error) {
	leaseName, leaseUID := req.GetLeaseName(), types.UID(req.GetLeaseUid())
	hookName, next, err := parseLeaseHookUpdate(req, now)
	if err != nil {
		return false, err
	}

	leaseRef := exporter.Status.LeaseRef
	if assigned.uid == "" {
		leaseRef = nil // the assigned lease is gone
	}
	isAssigned := leaseRef != nil && leaseRef.Name == leaseName && assigned.uid == leaseUID
	if leaseRef != nil && !isAssigned {
		return false, status.Errorf(codes.FailedPrecondition,
			"exporter is assigned to lease %s (uid %s), not %s (uid %s)", leaseRef.Name, assigned.uid, leaseName, leaseUID)
	}
	record := exporter.Status.LeaseHooks
	if !record.IsFor(leaseName, leaseUID) {
		record = nil
	}

	var current **jumpstarterdevv1alpha1.LeaseHookStatus
	if hookName == "beforeLease" {
		// Setup starts (or re-runs) only for the assigned lease; one that was
		// running when the lease ended may still finish.
		if !isAssigned && (record == nil || next.Phase == jumpstarterdevv1alpha1.LeaseHookPhaseRunning) {
			return false, status.Errorf(codes.FailedPrecondition, "lease %s is not assigned to this exporter", leaseName)
		}
		if record == nil {
			record = &jumpstarterdevv1alpha1.ExporterLeaseHooks{
				LeaseRef:   corev1.LocalObjectReference{Name: leaseName},
				LeaseUID:   leaseUID,
				ClientName: assigned.client,
			}
		}
		if record.AfterLease != nil {
			return false, status.Errorf(codes.FailedPrecondition, "afterLease hook of lease %s has already started", leaseName)
		}
		current = &record.BeforeLease
	} else {
		if record == nil {
			return false, status.Errorf(codes.FailedPrecondition, "no lease hook record for lease %s", leaseName)
		}
		if record.BeforeLease == nil || !record.BeforeLease.Phase.Finished() {
			return false, status.Errorf(codes.FailedPrecondition, "beforeLease hook of lease %s has not finished", leaseName)
		}
		current = &record.AfterLease
	}

	if prev := *current; prev != nil {
		if prev.Phase == next.Phase && prev.Attempts == next.Attempts &&
			prev.OnFailure == next.OnFailure && prev.Message == next.Message {
			return false, nil
		}
		switch {
		case prev.Phase.Finished():
			return false, status.Errorf(codes.FailedPrecondition,
				"%s hook of lease %s has already finished (%s)", hookName, leaseName, prev.Phase)
		case next.Phase == jumpstarterdevv1alpha1.LeaseHookPhaseRunning && next.Attempts <= prev.Attempts:
			return false, status.Errorf(codes.FailedPrecondition,
				"%s hook of lease %s is already running (attempt %d)", hookName, leaseName, prev.Attempts)
		case next.Phase != jumpstarterdevv1alpha1.LeaseHookPhaseRunning && next.Attempts != prev.Attempts:
			// A late outcome from an earlier attempt, for example one an exporter
			// process sent before it was replaced, must not finish a newer one.
			return false, status.Errorf(codes.FailedPrecondition,
				"%s hook of lease %s is running attempt %d, not %d", hookName, leaseName, prev.Attempts, next.Attempts)
		}
	} else if next.Phase != jumpstarterdevv1alpha1.LeaseHookPhaseRunning &&
		next.Phase != jumpstarterdevv1alpha1.LeaseHookPhaseSkipped {
		return false, status.Errorf(codes.FailedPrecondition,
			"%s hook of lease %s has not started", hookName, leaseName)
	}

	*current = next
	exporter.Status.LeaseHooks = record
	return true, nil
}

// protoStatusToString converts the proto ExporterStatus enum to the CRD string value
func protoStatusToString(status pb.ExporterStatus) string {
	switch status {
	case pb.ExporterStatus_EXPORTER_STATUS_OFFLINE:
		return jumpstarterdevv1alpha1.ExporterStatusOffline
	case pb.ExporterStatus_EXPORTER_STATUS_AVAILABLE:
		return jumpstarterdevv1alpha1.ExporterStatusAvailable
	case pb.ExporterStatus_EXPORTER_STATUS_BEFORE_LEASE_HOOK:
		return jumpstarterdevv1alpha1.ExporterStatusBeforeLeaseHook
	case pb.ExporterStatus_EXPORTER_STATUS_LEASE_READY:
		return jumpstarterdevv1alpha1.ExporterStatusLeaseReady
	case pb.ExporterStatus_EXPORTER_STATUS_AFTER_LEASE_HOOK:
		return jumpstarterdevv1alpha1.ExporterStatusAfterLeaseHook
	case pb.ExporterStatus_EXPORTER_STATUS_BEFORE_LEASE_HOOK_FAILED:
		return jumpstarterdevv1alpha1.ExporterStatusBeforeLeaseHookFailed
	case pb.ExporterStatus_EXPORTER_STATUS_AFTER_LEASE_HOOK_FAILED:
		return jumpstarterdevv1alpha1.ExporterStatusAfterLeaseHookFailed
	default:
		return jumpstarterdevv1alpha1.ExporterStatusUnspecified
	}
}

func applyUnregisterStatus(exporter *jumpstarterdevv1alpha1.Exporter, reason string) {
	exporter.Status.ExporterStatusValue = jumpstarterdevv1alpha1.ExporterStatusOffline
	statusMessage := reason
	if statusMessage == "" {
		statusMessage = "Exporter unregistered"
	}
	exporter.Status.StatusMessage = statusMessage
	syncOnlineConditionWithStatus(exporter)
	meta.SetStatusCondition(&exporter.Status.Conditions, metav1.Condition{
		Type:               string(jumpstarterdevv1alpha1.ExporterConditionTypeRegistered),
		Status:             metav1.ConditionFalse,
		ObservedGeneration: exporter.Generation,
		Reason:             "Unregister",
		Message:            "Exporter unregistered from the controller and became offline.",
	})
}

// syncOnlineConditionWithStatus updates the Online condition based on ExporterStatusValue.
// This ensures the deprecated Online boolean field in the protobuf API stays consistent
// with the new ExporterStatusValue field.
func syncOnlineConditionWithStatus(exporter *jumpstarterdevv1alpha1.Exporter) {
	isOnline := exporter.Status.ExporterStatusValue != jumpstarterdevv1alpha1.ExporterStatusOffline &&
		exporter.Status.ExporterStatusValue != jumpstarterdevv1alpha1.ExporterStatusUnspecified &&
		exporter.Status.ExporterStatusValue != ""

	if isOnline {
		meta.SetStatusCondition(&exporter.Status.Conditions, metav1.Condition{
			Type:               string(jumpstarterdevv1alpha1.ExporterConditionTypeOnline),
			Status:             metav1.ConditionTrue,
			ObservedGeneration: exporter.Generation,
			Reason:             "StatusReported",
			Message:            fmt.Sprintf("Exporter reported status: %s", exporter.Status.ExporterStatusValue),
		})
	} else {
		meta.SetStatusCondition(&exporter.Status.Conditions, metav1.Condition{
			Type:               string(jumpstarterdevv1alpha1.ExporterConditionTypeOnline),
			Status:             metav1.ConditionFalse,
			ObservedGeneration: exporter.Generation,
			Reason:             "Offline",
			Message:            exporter.Status.StatusMessage,
		})
	}
}

// checkExporterStatusForDriverCalls validates that the exporter is in a status
// that allows driver calls. This check is performed by the controller before
// allowing clients to dial, so we can reject immediately even if the exporter
// is offline or in an invalid state.
//
// Allowed statuses:
//   - LeaseReady: Normal operation, lease is active
//   - BeforeLeaseHook: Hook is running, allows j commands from hooks
//   - AfterLeaseHook: Hook is running, allows j commands from hooks
//   - Unspecified/"": Backwards compatibility with old exporters that don't report status
func checkExporterStatusForDriverCalls(exporterStatus string) error {
	switch exporterStatus {
	case jumpstarterdevv1alpha1.ExporterStatusLeaseReady,
		jumpstarterdevv1alpha1.ExporterStatusBeforeLeaseHook,
		jumpstarterdevv1alpha1.ExporterStatusAfterLeaseHook:
		return nil
	case jumpstarterdevv1alpha1.ExporterStatusUnspecified, "":
		// Allow for backwards compatibility with old exporters that don't report status.
		// The exporter-side check will still validate if it's a new exporter.
		return nil
	case jumpstarterdevv1alpha1.ExporterStatusOffline:
		return status.Errorf(codes.FailedPrecondition, "exporter is offline")
	case jumpstarterdevv1alpha1.ExporterStatusAvailable:
		return status.Errorf(codes.FailedPrecondition, "exporter is not ready (status: Available)")
	case jumpstarterdevv1alpha1.ExporterStatusBeforeLeaseHookFailed:
		return status.Errorf(codes.FailedPrecondition, "exporter beforeLease hook failed")
	case jumpstarterdevv1alpha1.ExporterStatusAfterLeaseHookFailed:
		return status.Errorf(codes.FailedPrecondition, "exporter afterLease hook failed")
	default:
		return status.Errorf(codes.FailedPrecondition, "exporter not ready (status: %s)", exporterStatus)
	}
}

//nolint:gocyclo // one stream, with the checks and the events it has in the order they happen
func (s *ControllerService) Listen(req *pb.ListenRequest, stream pb.ControllerService_ListenServer) error {
	ctx := stream.Context()
	logger := log.FromContext(ctx)

	exporter, err := s.authenticateExporter(ctx)
	if err != nil {
		return err
	}

	logger = logger.WithValues("exporter", exporter.Name)

	leaseName := req.GetLeaseName()
	if leaseName == "" {
		err := fmt.Errorf("empty lease name")
		logger.Error(err, "lease name not specified in dial request")
		return err
	}

	logger = logger.WithValues("lease_id", leaseName)

	var lease jumpstarterdevv1alpha1.Lease
	if err := s.Client.Get(
		ctx,
		types.NamespacedName{Namespace: exporter.Namespace, Name: leaseName},
		&lease,
	); err != nil {
		logger.Error(err, "unable to get lease")
		return err
	}

	logger = logger.WithValues(leaseCorrelation(&lease, exporter.Name)...)

	if !lease.HasBoundExporter(exporter.Name) {
		err := fmt.Errorf("permission denied")
		logger.Error(err, "lease not held by exporter")
		return err
	}

	// Each Listen() goroutine gets its own listenQueue with a fresh channel,
	// so a reconnecting exporter never shares a channel with the old goroutine
	// (which would cause tokens to be delivered to the wrong reader).
	wrapper := &listenQueue{
		ch:   make(chan *pb.ListenResponse, 8),
		done: make(chan struct{}),
	}
	queueKey := listenQueueKey(leaseName, exporter.Name)
	listenMu := s.acquireLeaseLock(queueKey)
	// Swap our queue in, signaling any previous listener to exit.
	s.swapListenQueue(queueKey, wrapper)
	defer func() {
		listenMu.Lock()
		wrapper.closeDone()
		listenMu.Unlock()
		s.listenQueues.CompareAndDelete(queueKey, wrapper)
		s.releaseLeaseLock(queueKey)
	}()

	// The forward instructions of the lease (JEP-0016). An exporter that
	// reports no ports cannot be in a forward: it gets none, and a lease
	// without forwards has none.
	var forwards *listenForwards
	var leaseChanged *leaseChanges
	var leaseSignal <-chan struct{}
	// While the beforeLease hook of the exporter is not complete, the stream
	// waits for the status that the exporter reports. ReportStatus of this
	// process tells it (statusChanged). The poll is for a report that another
	// replica of the controller got: its interval grows, and it stops when
	// the hook failed.
	var statusChanged <-chan struct{}
	var setupPoll <-chan time.Time
	var pollTimer *time.Timer
	pollInterval := s.forwardSetupPollInterval()
	if lease.HasForwards() && len(exporter.Ports()) > 0 {
		forwards = &listenForwards{
			service:      s,
			stream:       stream,
			leaseKey:     client.ObjectKeyFromObject(&lease),
			leaseUID:     lease.UID,
			exporterName: exporter.Name,
			sent:         map[string]bool{},
		}
		watchCtx, stopWatch := context.WithCancel(ctx)
		defer stopWatch()
		leaseChanged = s.watchLeaseChanges(watchCtx, forwards.leaseKey)
		leaseSignal = leaseChanged.signal
		// A forward starts after the beforeLease hook of the exporter.
		if exporterReadyForForwards(exporter) {
			forwards.ready = true
			if err := forwards.sync(ctx, nil); err != nil {
				logger.Error(err, "unable to send forward setups")
				return err
			}
			if forwards.sendErr != nil {
				return forwards.sendErr
			}
		} else {
			// The subscription starts with one signal: the exporter can have
			// reported its status after this call read it.
			changes, unsubscribe := s.exporterStatusChanges.subscribe(client.ObjectKeyFromObject(exporter))
			defer unsubscribe()
			statusChanged = changes
			pollTimer = time.NewTimer(pollInterval)
			defer pollTimer.Stop()
			if !exporterHookFailed(exporter) {
				setupPoll = pollTimer.C
			}
		}
	}

	// startForwards looks at the exporter and, when its beforeLease hook is
	// complete, sends the forward setups. polled says that the poll asked.
	startForwards := func(polled bool) error {
		var current jumpstarterdevv1alpha1.Exporter
		err := s.Client.Get(ctx, client.ObjectKeyFromObject(exporter), &current)
		switch {
		case err != nil:
			logger.Error(err, "unable to get exporter for its forward setups")
		case exporterReadyForForwards(&current):
			statusChanged, setupPoll = nil, nil
			forwards.ready = true
			if err := forwards.sync(ctx, nil); err != nil {
				logger.Error(err, "unable to send forward setups")
				return err
			}
			return forwards.sendErr
		case exporterHookFailed(&current):
			// The hook failed: the forwards of this exporter do not start.
			// Only a new status report can change that.
			setupPoll = nil
			return nil
		}
		if polled || setupPoll == nil {
			if polled {
				pollInterval = min(pollInterval*2, maxForwardSetupPollInterval)
			}
			pollTimer.Reset(pollInterval)
			setupPoll = pollTimer.C
		}
		return nil
	}

	for {
		select {
		case <-ctx.Done():
			return nil
		case <-statusChanged:
			if err := startForwards(false); err != nil {
				return err
			}
		case <-setupPoll:
			if err := startForwards(true); err != nil {
				return err
			}
		case <-leaseSignal:
			if !forwards.ready {
				continue
			}
			if err := forwards.sync(ctx, leaseChanged.latest.Load()); err != nil {
				// The next change of the lease tries again.
				logger.Error(err, "unable to update forward instructions")
			}
			if forwards.sendErr != nil {
				return forwards.sendErr
			}
		case <-wrapper.done:
			// We've been superseded by a reconnecting Listen. Drain any
			// tokens already buffered in our channel so they still get
			// delivered to the exporter before we exit.
			for {
				select {
				case msg := <-wrapper.ch:
					if err := stream.Send(msg); err != nil {
						return err
					}
				default:
					return nil
				}
			}
		case msg := <-wrapper.ch:
			if err := stream.Send(msg); err != nil {
				return err
			}
		}
	}
}

// Status is a stream of status updates for the exporter.
// It is used to:
//   - Notify the exporter of the current status of the lease
//   - Track the exporter's last seen time
func (s *ControllerService) Status(req *pb.StatusRequest, stream pb.ControllerService_StatusServer) error {
	ctx := stream.Context()
	logger := log.FromContext(ctx)

	exporter, err := s.authenticateExporter(ctx)
	if err != nil {
		return err
	}

	if err := s.recordExporterCredential(ctx, exporter); err != nil {
		return err
	}

	logger = logger.WithValues("exporter", exporter.Name)

	watcher, err := s.Client.Watch(ctx, &jumpstarterdevv1alpha1.ExporterList{}, &client.ListOptions{
		FieldSelector: fields.OneTermEqualSelector("metadata.name", exporter.Name),
		Namespace:     exporter.Namespace,
	})
	if err != nil {
		logger.Error(err, "failed to watch exporter")
		return err
	}

	defer watcher.Stop()

	ticker := time.NewTicker(cmp.Or(s.StatusHeartbeatInterval, 10*time.Second))

	defer ticker.Stop()

	// use this to track that we are getting updates from the k8s watcher
	var watchedLastSeen *metav1.Time

	online := func() {
		original := client.MergeFrom(exporter.DeepCopy())
		exporter.Status.LastSeen = metav1.Now()

		if err = s.Client.Status().Patch(ctx, exporter, original); err != nil {
			logger.Error(err, "unable to update exporter status.lastSeen")
		}
	}

	// ticker does not tick instantly, thus calling online immediately once
	// https://github.com/golang/go/issues/17601
	select {
	case <-ctx.Done():
		return nil
	default:
		// When the Status stream first connects, the exporter is alive.
		// Clear any "Offline" ExporterStatusValue that may have been set by the
		// reconciler when the exporter was temporarily disconnected.
		// This is essential for old exporters (v0.7.x) that never call
		// ReportStatus and thus can't clear their own Offline status.
		original := client.MergeFrom(exporter.DeepCopy())
		exporter.Status.LastSeen = metav1.Now()
		if exporter.Status.ExporterStatusValue == jumpstarterdevv1alpha1.ExporterStatusOffline {
			logger.Info("Clearing stale Offline status on Status stream connect")
			exporter.Status.ExporterStatusValue = ""
			exporter.Status.StatusMessage = ""
		}
		if err = s.Client.Status().Patch(ctx, exporter, original); err != nil {
			logger.Error(err, "unable to update exporter status on initial connect")
		}
	}

	var lastPbStatusResponse *pb.StatusResponse
	for {
		select {
		case <-ctx.Done():
			logger.Info("Status stream terminated normally")
			return nil
		case <-ticker.C:
			// the k8s watchers sometimes stop functioning silently, so we need to detect it
			// by comparing the last seen time from the k8s watcher with the last seen time
			// from the exporter object we set in the online() function
			if watchedLastSeen != nil && !watchedLastSeen.Equal(&exporter.Status.LastSeen) {
				logger.Info("The exporter watcher seems to have stopped, terminating status stream")
				return fmt.Errorf("last seen time mismatch")
			}
			online()
		case result, ok := <-watcher.ResultChan():
			// Check if the watch channel has been closed
			if !ok {
				logger.Info("Watch channel closed, terminating status stream")
				return fmt.Errorf("watch channel closed")
			}

			switch result.Type {
			case watch.Added, watch.Modified, watch.Deleted:
				exporter = result.Object.(*jumpstarterdevv1alpha1.Exporter)
				// track the last seen time from the k8s watcher, so we can detect if
				// the watcher stops functioning
				watchedLastSeen = exporter.Status.LastSeen.DeepCopy()

				lease, err := s.assignedLease(ctx, exporter)
				if err != nil {
					logger.Error(err, "failed to get lease on exporter")
					return err
				}
				leased := lease != nil
				leaseName := (*string)(nil)
				leaseUID := (*string)(nil)
				clientName := (*string)(nil)
				var leaseContext map[string]string
				if leased {
					leaseName = &lease.Name
					clientName = &lease.Spec.ClientRef.Name
					leaseContext = lease.Spec.Context
					leaseUID = new(string(lease.UID))
				}

				status := pb.StatusResponse{
					Leased:     leased,
					LeaseName:  leaseName,
					LeaseUid:   leaseUID,
					ClientName: clientName,
					Context:    leaseContext,
					// Always set, even when empty: its presence tells the exporter
					// that this controller keeps lease hook records.
					LeaseHooks: exporter.Status.LeaseHooks.ToProtobuf(),
				}
				if proto.Equal(lastPbStatusResponse, &status) {
					jlog.Verbose(logger, "Not sending status update to exporter, it is the same as the last one")
				} else {
					logger.Info("Sending status update to exporter", "status", fmt.Sprintf("%+v", &status))
					if err = stream.Send(&status); err != nil {
						logger.Error(err, "Failed to send status update to exporter")
						return err
					}
					lastPbStatusResponse = proto.Clone(&status).(*pb.StatusResponse)
				}
			case watch.Error:
				logger.Error(fmt.Errorf("%+v", result.Object), "Received error when watching exporter")
				return fmt.Errorf("received error when watching exporter")
			}
		}
	}
}

func (s *ControllerService) Dial(ctx context.Context, req *pb.DialRequest) (*pb.DialResponse, error) {
	logger := log.FromContext(ctx)

	client, err := s.authenticateClient(ctx)
	if err != nil {
		return nil, err
	}

	logger = logger.WithValues("client", types.NamespacedName{
		Namespace: client.Namespace,
		Name:      client.Name,
	})

	leaseName := req.GetLeaseName()
	if leaseName == "" {
		err := fmt.Errorf("empty lease name")
		logger.Error(err, "lease name not specified in dial request")
		return nil, err
	}

	logger = logger.WithValues("lease_id", leaseName)

	var lease jumpstarterdevv1alpha1.Lease
	if err := s.Client.Get(
		ctx,
		types.NamespacedName{Namespace: client.Namespace, Name: leaseName},
		&lease,
	); err != nil {
		logger.Error(err, "unable to get lease")
		return nil, err
	}

	if !lease.IsAccessibleBy(client.Name) {
		err := status.Errorf(codes.PermissionDenied, "permission denied")
		logger.Error(err, "lease not accessible by client")
		return nil, err
	}

	exporterName, err := dialExporterName(&lease, req)
	if err != nil {
		logger.Error(err, "unable to get exporter referenced by lease")
		return nil, err
	}

	logger = logger.WithValues(leaseCorrelation(&lease, exporterName)...)

	var exporter jumpstarterdevv1alpha1.Exporter
	if err := s.Client.Get(ctx,
		types.NamespacedName{Namespace: client.Namespace, Name: exporterName}, &exporter); err != nil {
		logger.Error(err, "unable to get exporter referenced by lease")
		return nil, err
	}

	// Check if exporter status allows driver calls.
	// If the exporter is in "Available" status, this is a transient state during
	// lease setup (the exporter hasn't yet transitioned to LeaseReady). We retry
	// briefly server-side to handle the race condition, which also protects old
	// clients that don't have client-side Dial retry logic (issue #309).
	{
		retryDelay := 500 * time.Millisecond
		maxDelay := 3 * time.Second
		maxTotalWait := 30 * time.Second
		deadline := time.Now().Add(maxTotalWait)
		var statusErr error
		for attempt := 0; ; attempt++ {
			statusErr = checkExporterStatusForDriverCalls(exporter.Status.ExporterStatusValue)
			if statusErr == nil {
				break
			}
			// Only retry for Available status (transient during lease setup).
			// Other error statuses (Offline, HookFailed, etc.) are not transient.
			if exporter.Status.ExporterStatusValue != jumpstarterdevv1alpha1.ExporterStatusAvailable {
				break
			}
			if time.Now().Add(retryDelay).After(deadline) {
				// Next sleep would exceed the deadline; stop retrying.
				break
			}
			logger.Info("Exporter in Available status, waiting for lease setup",
				"attempt", attempt+1, "retryDelay", retryDelay)
			select {
			case <-ctx.Done():
				return nil, ctx.Err()
			case <-time.After(retryDelay):
			}
			// Exponential backoff capped at maxDelay.
			retryDelay = min(retryDelay*2, maxDelay)
			// Re-fetch exporter status
			if err := s.Client.Get(ctx,
				types.NamespacedName{Namespace: client.Namespace, Name: exporterName}, &exporter); err != nil {
				logger.Error(err, "unable to re-fetch exporter during Dial retry")
				return nil, err
			}
		}
		if statusErr != nil {
			logger.Info("Dial rejected due to exporter status",
				"status", exporter.Status.ExporterStatusValue,
				"error", statusErr.Error())
			return nil, statusErr
		}
	}

	router, ok := s.selectRouter(exporter.Labels)
	if !ok {
		err := fmt.Errorf("no router available")
		logger.Error(err, "no router available")
		return nil, err
	}

	logger.Info("selected router", "endpoint", router.Endpoint, "labels", router.Labels)

	endpoint := router.Endpoint

	stream := k8suuid.NewUUID()

	token, err := signRouterToken(string(stream), dialTokenLifetime)

	if err != nil {
		logger.Error(err, "unable to sign token")
		return nil, status.Errorf(codes.Internal, "unable to sign token")
	}

	response := &pb.ListenResponse{
		RouterEndpoint: endpoint,
		RouterToken:    token,
	}

	if err := s.sendToListener(ctx, listenQueueKey(leaseName, exporterName), response); err != nil {
		return nil, err
	}

	logger.Info("Client dial assigned stream", "stream", stream)
	return &pb.DialResponse{
		RouterEndpoint: endpoint,
		RouterToken:    token,
	}, nil
}

// dialExporterName returns the exporter that a Dial request connects to: the
// exporter of a scalar lease, or the exporter of the member that the request
// names. A member-form lease has no exporter of its own, so its request must
// name a role, and only a Bound member can be dialed.
func dialExporterName(lease *jumpstarterdevv1alpha1.Lease, req *pb.DialRequest) (string, error) {
	role := req.GetMemberName()
	if !lease.IsMemberForm() {
		if role != "" {
			return "", status.Errorf(codes.InvalidArgument,
				"lease %s has no members: member_name %q cannot be used", lease.Name, role)
		}
		if lease.Status.ExporterRef == nil {
			return "", fmt.Errorf("lease not active")
		}
		return lease.Status.ExporterRef.Name, nil
	}

	roles := strings.Join(lease.MemberNames(), ", ")
	if role == "" {
		return "", status.Errorf(codes.InvalidArgument,
			"lease %s has members: member_name is required, one of: %s", lease.Name, roles)
	}
	if !slices.Contains(lease.MemberNames(), role) {
		return "", status.Errorf(codes.InvalidArgument,
			"lease %s has no member %q, its members are: %s", lease.Name, role, roles)
	}
	member := lease.MemberStatus(role)
	if member == nil {
		return "", status.Errorf(codes.FailedPrecondition,
			"member %q of lease %s is not bound (state: %s)", role, lease.Name, jumpstarterdevv1alpha1.LeaseMemberStatePending)
	}
	if member.State != jumpstarterdevv1alpha1.LeaseMemberStateBound || member.ExporterRef == nil {
		if member.Reason == "" {
			return "", status.Errorf(codes.FailedPrecondition,
				"member %q of lease %s is not bound (state: %s)", role, lease.Name, member.State)
		}
		return "", status.Errorf(codes.FailedPrecondition,
			"member %q of lease %s is not bound (state: %s, reason: %s)", role, lease.Name, member.State, member.Reason)
	}
	return member.ExporterRef.Name, nil
}

// leaseCorrelation returns the log fields that identify the member of a lease
// that an exporter serves, and the template of the lease. They go with
// lease_id; a scalar lease that uses no template has none.
func leaseCorrelation(lease *jumpstarterdevv1alpha1.Lease, exporterName string) []any {
	var fields []any
	if member := lease.MemberStatusForExporter(exporterName); member != nil {
		fields = append(fields, "lease_member", member.Name)
	}
	if lease.Spec.TemplateRef != nil {
		fields = append(fields, "lease_template", lease.Spec.TemplateRef.Name)
	}
	return fields
}

func (s *ControllerService) GetLease(
	ctx context.Context,
	req *pb.GetLeaseRequest,
) (*pb.GetLeaseResponse, error) {
	client, err := s.authenticateClient(ctx)
	if err != nil {
		return nil, err
	}

	var lease jumpstarterdevv1alpha1.Lease
	if err := s.Client.Get(ctx, types.NamespacedName{
		Namespace: client.Namespace,
		Name:      req.Name,
	}, &lease); err != nil {
		return nil, err
	}

	if !lease.IsAccessibleBy(client.Name) {
		return nil, fmt.Errorf("GetLease permission denied")
	}

	var matchExpressions []*pb.LabelSelectorRequirement
	for _, exp := range lease.Spec.Selector.MatchExpressions {
		matchExpressions = append(matchExpressions, &pb.LabelSelectorRequirement{
			Key:      exp.Key,
			Operator: string(exp.Operator),
			Values:   exp.Values,
		})
	}

	var beginTime *timestamppb.Timestamp
	if lease.Status.BeginTime != nil {
		beginTime = timestamppb.New(lease.Status.BeginTime.Time)
	}
	var endTime *timestamppb.Timestamp
	if lease.Status.EndTime != nil {
		endTime = timestamppb.New(lease.Status.EndTime.Time)
	}
	var exporterUuid *string
	if lease.Status.ExporterRef != nil {
		var exporter jumpstarterdevv1alpha1.Exporter
		if err := s.Client.Get(
			ctx,
			types.NamespacedName{Namespace: client.Namespace, Name: lease.Status.ExporterRef.Name},
			&exporter,
		); err != nil {
			return nil, fmt.Errorf("GetLease fetch exporter uuid failed")
		}
		exporterUuid = (*string)(&exporter.UID)
	}

	var conditions []*pb.Condition
	for _, condition := range lease.Status.Conditions {
		conditions = append(conditions, &pb.Condition{
			Type:               &condition.Type,
			Status:             (*string)(&condition.Status),
			ObservedGeneration: &condition.ObservedGeneration,
			LastTransitionTime: &pb.Time{
				Seconds: &condition.LastTransitionTime.ProtoTime().Seconds,
				Nanos:   &condition.LastTransitionTime.ProtoTime().Nanos,
			},
			Reason:  &condition.Reason,
			Message: &condition.Message,
		})
	}

	resp := &pb.GetLeaseResponse{
		Selector:     &pb.LabelSelector{MatchExpressions: matchExpressions, MatchLabels: lease.Spec.Selector.MatchLabels},
		BeginTime:    beginTime,
		EndTime:      endTime,
		ExporterUuid: exporterUuid,
		Conditions:   conditions,
	}
	if lease.Spec.Duration != nil {
		resp.Duration = durationpb.New(lease.Spec.Duration.Duration)
	}
	return resp, nil
}

func (s *ControllerService) RequestLease(
	ctx context.Context,
	req *pb.RequestLeaseRequest,
) (*pb.RequestLeaseResponse, error) {
	client, err := s.authenticateClient(ctx)
	if err != nil {
		return nil, err
	}

	var matchLabels map[string]string
	var matchExpressions []metav1.LabelSelectorRequirement
	if req.Selector != nil {
		matchLabels = req.Selector.MatchLabels
		for _, exp := range req.Selector.MatchExpressions {
			matchExpressions = append(matchExpressions, metav1.LabelSelectorRequirement{
				Key:      exp.Key,
				Operator: metav1.LabelSelectorOperator(exp.Operator),
				Values:   exp.Values,
			})
		}
	}

	leaseName, err := uuid.NewV7()
	if err != nil {
		return nil, err
	}

	var lease = jumpstarterdevv1alpha1.Lease{
		ObjectMeta: metav1.ObjectMeta{
			Namespace: client.Namespace,
			Name:      leaseName.String(),
		},
		Spec: jumpstarterdevv1alpha1.LeaseSpec{
			ClientRef: corev1.LocalObjectReference{
				Name: client.Name,
			},
			Selector: metav1.LabelSelector{
				MatchLabels:      matchLabels,
				MatchExpressions: matchExpressions,
			},
		},
	}
	if req.Duration != nil {
		lease.Spec.Duration = &metav1.Duration{Duration: req.Duration.AsDuration()}
	}
	if err := s.Client.Create(ctx, &lease); err != nil {
		return nil, err
	}

	return &pb.RequestLeaseResponse{
		Name: lease.Name,
	}, nil
}

func (s *ControllerService) releaseLeaseAsExporter(
	ctx context.Context,
	exporter *jumpstarterdevv1alpha1.Exporter,
	req *pb.ReleaseLeaseRequest,
) (*pb.ReleaseLeaseResponse, error) {
	var lease jumpstarterdevv1alpha1.Lease
	if err := s.Client.Get(ctx, types.NamespacedName{
		Namespace: exporter.Namespace,
		Name:      req.Name,
	}, &lease); err != nil {
		if apierrors.IsNotFound(err) {
			return nil, status.Errorf(codes.NotFound, "lease %s not found", req.Name)
		}
		return nil, status.Errorf(codes.Internal, "failed to get lease: %s", err)
	}

	logger := log.FromContext(ctx).WithValues(
		"lease", lease.Name,
		"namespace", lease.Namespace,
		"exporter", exporter.Name,
		"path", "ReleaseLease",
	)

	if lease.IsMemberForm() {
		if err := s.releaseMemberAsExporter(ctx, logger, &lease, exporter.Name); err != nil {
			if errors.Is(err, errLeaseNotHeld) {
				return nil, status.Errorf(codes.FailedPrecondition,
					"lease %s is not held by exporter %s", req.Name, exporter.Name)
			}
			logger.Error(err, "failed to mark lease member lost", "outcome", "failed")
			return nil, status.Errorf(codes.Internal, "failed to release lease: %s", err)
		}
		return &pb.ReleaseLeaseResponse{}, nil
	}

	if lease.Status.ExporterRef == nil || lease.Status.ExporterRef.Name != exporter.Name {
		logger.Info("Lease release request rejected", "outcome", "rejected")
		return nil, status.Errorf(codes.FailedPrecondition,
			"lease %s is not held by exporter %s", req.Name, exporter.Name)
	}

	// Idempotent: already ended or marked for release
	if lease.Status.Ended || lease.Spec.Release {
		outcome := "already_released"
		if lease.Status.Ended {
			outcome = "already_ended"
		}
		logger.Info("Lease release request is idempotent", "outcome", outcome)
		return &pb.ReleaseLeaseResponse{}, nil
	}

	original := client.MergeFrom(lease.DeepCopy())
	lease.Spec.Release = true

	if err := s.Client.Patch(ctx, &lease, original); err != nil {
		logger.Error(err, "failed to mark lease for release", "outcome", "failed")
		return nil, status.Errorf(codes.Internal, "failed to mark lease for release: %s", err)
	}

	logger.Info("Lease marked for release by exporter", "outcome", "newly_marked")

	return &pb.ReleaseLeaseResponse{}, nil
}

func (s *ControllerService) releaseLeaseAsClient(
	ctx context.Context,
	jclient *jumpstarterdevv1alpha1.Client,
	req *pb.ReleaseLeaseRequest,
) (*pb.ReleaseLeaseResponse, error) {
	var lease jumpstarterdevv1alpha1.Lease
	if err := s.Client.Get(ctx, types.NamespacedName{
		Namespace: jclient.Namespace,
		Name:      req.Name,
	}, &lease); err != nil {
		return nil, err
	}

	logger := log.FromContext(ctx).WithValues(
		"lease", lease.Name,
		"namespace", lease.Namespace,
		"client", jclient.Name,
		"path", "ReleaseLease",
	)

	// Release is destructive and ends the lease for everyone, so it is restricted
	// to the owner. Shared clients keep read/list/dial access via IsAccessibleBy.
	if !lease.IsOwnedBy(jclient.Name) {
		logger.Info("Lease release request rejected", "outcome", "rejected")
		return nil, status.Errorf(codes.PermissionDenied, "ReleaseLease permission denied: only lease owner can release")
	}

	// Idempotent: already ended or marked for release
	if lease.Status.Ended || lease.Spec.Release {
		outcome := "already_released"
		if lease.Status.Ended {
			outcome = "already_ended"
		}
		logger.Info("Lease release request is idempotent", "outcome", outcome)
		return &pb.ReleaseLeaseResponse{}, nil
	}

	original := client.MergeFrom(lease.DeepCopy())
	lease.Spec.Release = true

	if err := s.Client.Patch(ctx, &lease, original); err != nil {
		logger.Error(err, "failed to mark lease for release", "outcome", "failed")
		return nil, err
	}

	logger.Info("Lease marked for release by client", "outcome", "newly_marked")

	return &pb.ReleaseLeaseResponse{}, nil
}

func (s *ControllerService) ReleaseLease(
	ctx context.Context,
	req *pb.ReleaseLeaseRequest,
) (*pb.ReleaseLeaseResponse, error) {
	// Route based on jumpstarter-kind metadata to avoid spurious auth failures
	if s.getAuth().IsExporter(ctx) {
		exporter, err := s.authenticateExporter(ctx)
		if err != nil {
			return nil, err
		}
		return s.releaseLeaseAsExporter(ctx, exporter, req)
	}

	jclient, err := s.authenticateClient(ctx)
	if err != nil {
		return nil, err
	}

	return s.releaseLeaseAsClient(ctx, jclient, req)
}

func (s *ControllerService) ListLeases(
	ctx context.Context,
	req *pb.ListLeasesRequest,
) (*pb.ListLeasesResponse, error) {
	jclient, err := s.authenticateClient(ctx)
	if err != nil {
		return nil, err
	}

	var leases jumpstarterdevv1alpha1.LeaseList
	if err := s.Client.List(
		ctx,
		&leases,
		client.InNamespace(jclient.Namespace),
		controller.MatchingActiveLeases(),
	); err != nil {
		return nil, err
	}

	var leaseNames []string
	for _, lease := range leases.Items {
		if lease.IsAccessibleBy(jclient.Name) {
			leaseNames = append(leaseNames, lease.Name)
		}
	}

	return &pb.ListLeasesResponse{
		Names: leaseNames,
	}, nil
}

func (s *ControllerService) Start(ctx context.Context) error {
	logger := log.FromContext(ctx)

	dnsnames, ipaddresses, err := endpointToSAN(controllerEndpoint())
	if err != nil {
		return err
	}

	cert, _, err := LoadTLSCertificate("jumpstarter controller", dnsnames, ipaddresses)
	if err != nil {
		return err
	}

	opts := append(s.ServerOptions,
		grpc.ChainUnaryInterceptor(func(
			gctx context.Context,
			req any,
			_ *grpc.UnaryServerInfo,
			handler grpc.UnaryHandler,
		) (resp any, err error) {
			return handler(jlog.LogContext(gctx), req)
		}, recovery.UnaryServerInterceptor()),
		grpc.ChainStreamInterceptor(func(
			srv any,
			ss grpc.ServerStream,
			_ *grpc.StreamServerInfo,
			handler grpc.StreamHandler,
		) error {
			return handler(srv, &wrappedStream{ServerStream: ss})
		}, recovery.StreamServerInterceptor()),
	)
	server := grpc.NewServer(opts...)

	pb.RegisterControllerServiceServer(server, s)
	cpb.RegisterClientServiceServer(
		server,
		clientsvcv1.NewClientService(s.Client, *s.getAuth(), s.effectiveMaxTags(), s.Signer, s.effectiveHiddenLabelKeys(), s.effectiveDeprecatedLabelKeys()),
	)

	// Register the standard gRPC health checking service (grpc.health.v1.Health).
	// This is unauthenticated by design so that monitoring tools (Kubernetes
	// liveness/readiness probes, load balancers, etc.) can call Check/Watch
	// without credentials.
	hs := health.NewServer()
	healthpb.RegisterHealthServer(server, hs)
	hs.SetServingStatus("", healthpb.HealthCheckResponse_SERVING)

	// Register reflection service on gRPC server.
	reflection.Register(server)

	// Register gRPC gateway
	gwmux := gwruntime.NewServeMux()

	// The controller multiplexes gRPC (h2) and REST (http/1.1) on a single port,
	// so it needs NextProtos — which LoadTLSCredentials doesn't expose.
	listener, err := tls.Listen("tcp", ":8082", &tls.Config{
		Certificates: []tls.Certificate{*cert},
		MinVersion:   tls.VersionTLS12,
		NextProtos:   []string{"http/1.1", "h2"},
	})
	if err != nil {
		return err
	}

	logger.Info("Starting Controller grpc service on port 8082")

	go func() {
		<-ctx.Done()
		logger.Info("Stopping Controller gRPC service")
		server.Stop()
	}()

	return http.Serve(listener, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.ProtoMajor == 2 && strings.HasPrefix(
			r.Header.Get("Content-Type"), "application/grpc") {
			server.ServeHTTP(w, r)
		} else {
			gwmux.ServeHTTP(w, r)
		}
	}))
}

// SetupWithManager sets up the controller with the Manager.
func (s *ControllerService) SetupWithManager(mgr ctrl.Manager) error {
	return mgr.Add(s)
}
