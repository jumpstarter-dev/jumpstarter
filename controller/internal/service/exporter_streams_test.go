/*
Copyright 2026.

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
	"errors"
	"fmt"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	. "github.com/onsi/ginkgo/v2"
	. "github.com/onsi/gomega"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/kubernetes/scheme"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/cache"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"
	"sigs.k8s.io/controller-runtime/pkg/config"
	metricsserver "sigs.k8s.io/controller-runtime/pkg/metrics/server"

	jumpstarterdevv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/v1alpha1"
	"github.com/jumpstarter-dev/jumpstarter/controller/internal/controller"
	"github.com/jumpstarter-dev/jumpstarter/controller/internal/oidc"
	pb "github.com/jumpstarter-dev/jumpstarter/controller/internal/protocol/jumpstarter/v1"
)

var testExporterKey = client.ObjectKey{Namespace: "default", Name: "test-exporter"}

func getTestExporter(t *testing.T, c client.Reader) *jumpstarterdevv1alpha1.Exporter {
	t.Helper()
	var exporter jumpstarterdevv1alpha1.Exporter
	if err := c.Get(context.Background(), testExporterKey, &exporter); err != nil {
		t.Fatal(err)
	}
	return &exporter
}

// recordLeaseHooks changes something of test-exporter that its Status snapshot
// shows, then wakes its streams, as the informer does once it has the change.
func recordLeaseHooks(svc *ControllerService, store client.Client, lease string) error {
	patch := fmt.Appendf(nil, `{"status":{"leaseHooks":{"leaseRef":{"name":%q}}}}`, lease)
	exporter := &jumpstarterdevv1alpha1.Exporter{ObjectMeta: metav1.ObjectMeta{Namespace: "default", Name: "test-exporter"}}
	if err := store.Status().Patch(context.Background(), exporter, client.RawPatch(types.MergePatchType, patch)); err != nil {
		return err
	}
	svc.Streams.Wake(testExporterKey)
	return nil
}

func assignedTestLease(name, clientName string) *jumpstarterdevv1alpha1.Lease {
	return &jumpstarterdevv1alpha1.Lease{
		ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: "default", UID: types.UID("uid-" + name)},
		Spec:       jumpstarterdevv1alpha1.LeaseSpec{ClientRef: corev1.LocalObjectReference{Name: clientName}},
		Status:     jumpstarterdevv1alpha1.LeaseStatus{ExporterRef: &corev1.LocalObjectReference{Name: "test-exporter"}},
	}
}

// startStatus runs Status on stream and returns its result once it ends.
func startStatus(svc *ControllerService, stream pb.ControllerService_StatusServer) <-chan error {
	done := make(chan error, 1)
	go func() { done <- svc.Status(&pb.StatusRequest{}, stream) }()
	return done
}

func nextStatus(t *testing.T, sent <-chan *pb.StatusResponse) *pb.StatusResponse {
	t.Helper()
	select {
	case resp := <-sent:
		return resp
	case <-time.After(5 * time.Second):
		t.Fatal("timed out waiting for a StatusResponse")
		return nil
	}
}

func waitStatusEnd(t *testing.T, done <-chan error) error {
	t.Helper()
	select {
	case err := <-done:
		return err
	case <-time.After(5 * time.Second):
		t.Fatal("Status did not end")
		return nil
	}
}

// gatedStatusStream records each response as its Send starts, then holds the
// Send until the test opens the gate once or the stream's context ends, like a
// gRPC Send stuck behind a client that does not read.
type gatedStatusStream struct {
	pb.ControllerService_StatusServer
	ctx  context.Context
	sent chan *pb.StatusResponse
	gate chan struct{}
}

func (s *gatedStatusStream) Context() context.Context { return s.ctx }

func (s *gatedStatusStream) Send(r *pb.StatusResponse) error {
	s.sent <- r
	select {
	case <-s.gate:
		return nil
	case <-s.ctx.Done():
		return s.ctx.Err()
	}
}

// An update can land while the stream's first read of the exporter is under
// way. The stream must still send it, although that read returns the state from
// before it.
func TestStatusStreamSendsUpdateRacingFirstRead(t *testing.T) {
	svc, store := leaseHooksService(t, jumpstarterdevv1alpha1.ExporterStatus{})
	var raced atomic.Bool
	svc.Cache = interceptor.NewClient(store, interceptor.Funcs{
		Get: func(ctx context.Context, c client.WithWatch, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
			err := c.Get(ctx, key, obj, opts...)
			if raced.CompareAndSwap(false, true) {
				err = errors.Join(err, recordLeaseHooks(svc, store, "a"))
			}
			return err
		},
	})

	ctx, cancel := context.WithCancel(exporterRPCContext(context.Background()))
	defer cancel()
	stream := &capturingStatusStream{ctx: ctx, sent: make(chan *pb.StatusResponse, 2)}
	done := startStatus(svc, stream)
	for _, want := range []string{"", "a"} {
		if got := nextStatus(t, stream.sent).GetLeaseHooks().GetLeaseName(); got != want {
			t.Fatalf("sent the record of lease %q, want %q", got, want)
		}
	}
	cancel()
	if err := waitStatusEnd(t, done); err != nil {
		t.Fatalf("Status: %v", err)
	}
}

// A stream stuck in Send must not hold up the informer, which wakes every
// stream. Once unstuck, it sends the latest state, not the updates it missed.
func TestStatusStreamStuckInSendKeepsOnlyLatestState(t *testing.T) {
	svc, store := leaseHooksService(t, jumpstarterdevv1alpha1.ExporterStatus{})
	ctx, cancel := context.WithCancel(exporterRPCContext(context.Background()))
	defer cancel()
	stream := &gatedStatusStream{ctx: ctx, sent: make(chan *pb.StatusResponse, 10), gate: make(chan struct{})}
	done := startStatus(svc, stream)
	nextStatus(t, stream.sent) // the first snapshot, whose Send is now stuck

	for _, lease := range []string{"a", "b", "c"} {
		if err := recordLeaseHooks(svc, store, lease); err != nil {
			t.Fatal(err)
		}
	}
	stream.gate <- struct{}{}
	if got := nextStatus(t, stream.sent).GetLeaseHooks().GetLeaseName(); got != "c" {
		t.Fatalf("after Send came unstuck the stream sent the record of lease %q, want the latest, c", got)
	}
	// That Send is stuck too, until the stream's context ends and fails it.
	cancel()
	if err := waitStatusEnd(t, done); !errors.Is(err, context.Canceled) {
		t.Fatalf("Status ended with %v, want the failed Send's %v", err, context.Canceled)
	}
}

// An exporter that reconnects before its old stream has ended has two streams
// for a while. Both get updates, and the old one ending leaves the new one be.
func TestOverlappingStatusStreams(t *testing.T) {
	svc, store := leaseHooksService(t, jumpstarterdevv1alpha1.ExporterStatus{})
	open := func() (*capturingStatusStream, func()) {
		ctx, cancel := context.WithCancel(exporterRPCContext(context.Background()))
		stream := &capturingStatusStream{ctx: ctx, sent: make(chan *pb.StatusResponse, 2)}
		done := startStatus(svc, stream)
		nextStatus(t, stream.sent)
		return stream, func() {
			cancel()
			if err := waitStatusEnd(t, done); err != nil {
				t.Errorf("Status: %v", err)
			}
		}
	}
	oldStream, endOld := open()
	newStream, endNew := open()
	defer endNew()

	if err := recordLeaseHooks(svc, store, "a"); err != nil {
		t.Fatal(err)
	}
	for name, stream := range map[string]*capturingStatusStream{"old": oldStream, "new": newStream} {
		if got := nextStatus(t, stream.sent).GetLeaseHooks().GetLeaseName(); got != "a" {
			t.Fatalf("%s stream sent the record of lease %q, want a", name, got)
		}
	}
	endOld()
	if err := recordLeaseHooks(svc, store, "b"); err != nil {
		t.Fatal(err)
	}
	if got := nextStatus(t, newStream.sent).GetLeaseHooks().GetLeaseName(); got != "b" {
		t.Fatalf("new stream sent the record of lease %q after the old one ended, want b", got)
	}
}

// A stream serves only the Exporter object that authenticated it. It ends with
// Unavailable when the cache does not hold that one, so that the exporter
// reconnects and authentication decides.
func TestStatusStreamEndsWithoutItsExporter(t *testing.T) {
	replace := func(t *testing.T, store client.Client) {
		replacement := getTestExporter(t, store)
		if err := store.Delete(context.Background(), replacement); err != nil {
			t.Fatal(err)
		}
		replacement.UID, replacement.ResourceVersion = "replacement", ""
		if err := store.Create(context.Background(), replacement); err != nil {
			t.Fatal(err)
		}
	}
	for name, change := range map[string]func(t *testing.T, store client.Client){
		"deleted": func(t *testing.T, store client.Client) {
			if err := store.Delete(context.Background(), getTestExporter(t, store)); err != nil {
				t.Fatal(err)
			}
		},
		"replaced under its name": replace,
	} {
		t.Run(name, func(t *testing.T) {
			svc, store := leaseHooksService(t, jumpstarterdevv1alpha1.ExporterStatus{})
			stream := &capturingStatusStream{ctx: exporterRPCContext(t.Context()), sent: make(chan *pb.StatusResponse, 1)}
			done := startStatus(svc, stream)
			nextStatus(t, stream.sent)
			change(t, store)
			svc.Streams.Wake(testExporterKey)
			if err := waitStatusEnd(t, done); status.Code(err) != codes.Unavailable {
				t.Fatalf("Status ended with %v, want Unavailable", err)
			}
		})
	}
	// Authentication reads the API server, which the cache can be behind.
	t.Run("cache still holds its predecessor", func(t *testing.T) {
		svc, _ := leaseHooksService(t, jumpstarterdevv1alpha1.ExporterStatus{})
		_, behind := leaseHooksService(t, jumpstarterdevv1alpha1.ExporterStatus{})
		replace(t, behind)
		svc.Cache = behind
		stream := &capturingStatusStream{ctx: exporterRPCContext(t.Context()), sent: make(chan *pb.StatusResponse, 1)}
		if err := waitStatusEnd(t, startStatus(svc, stream)); status.Code(err) != codes.Unavailable {
			t.Fatalf("Status ended with %v, want Unavailable", err)
		}
		if len(stream.sent) != 0 {
			t.Fatalf("sent the predecessor's %v", <-stream.sent)
		}
	})
	t.Run("replaced and leased between its reads", func(t *testing.T) {
		svc, store := leaseHooksService(t, jumpstarterdevv1alpha1.ExporterStatus{})
		replaced := sync.OnceFunc(func() {
			replace(t, store)
			if err := store.Create(context.Background(), assignedTestLease("next", "client")); err != nil {
				t.Error(err)
			}
		})
		svc.Cache = interceptor.NewClient(store, interceptor.Funcs{
			Get: func(ctx context.Context, c client.WithWatch, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
				defer replaced()
				return c.Get(ctx, key, obj, opts...)
			},
			List: func(ctx context.Context, c client.WithWatch, list client.ObjectList, opts ...client.ListOption) error {
				defer replaced()
				return c.List(ctx, list, opts...)
			},
		})
		stream := &capturingStatusStream{ctx: exporterRPCContext(t.Context()), sent: make(chan *pb.StatusResponse, 1)}
		done := startStatus(svc, stream)
		select {
		case sent := <-stream.sent:
			t.Fatalf("sent the replacement's %v", sent)
		case err := <-done:
			if status.Code(err) != codes.Unavailable {
				t.Fatalf("Status ended with %v, want Unavailable", err)
			}
		}
	})
}

// The heartbeat patches the exporter by name, so once the exporter is replaced
// it patches the successor, and the patch returns the successor. The stream
// still serves only the exporter that authenticated it.
func TestStatusStreamDoesNotAdoptASuccessorItsHeartbeatPatched(t *testing.T) {
	svc, store := leaseHooksService(t, jumpstarterdevv1alpha1.ExporterStatus{})
	svc.StatusHeartbeatInterval = 20 * time.Millisecond
	ctx := exporterRPCContext(t.Context())
	stream := &capturingStatusStream{ctx: ctx, sent: make(chan *pb.StatusResponse, 1)}
	done := startStatus(svc, stream)
	nextStatus(t, stream.sent)

	if err := store.Delete(ctx, getTestExporter(t, store)); err != nil {
		t.Fatal(err)
	}
	successor := &jumpstarterdevv1alpha1.Exporter{
		ObjectMeta: metav1.ObjectMeta{Name: "test-exporter", Namespace: "default", UID: "successor"},
	}
	if err := store.Create(ctx, successor); err != nil {
		t.Fatal(err)
	}
	deadline := time.Now().Add(5 * time.Second)
	for getTestExporter(t, store).Status.LastSeen.IsZero() {
		if time.Now().After(deadline) {
			t.Fatal("no heartbeat patched the successor")
		}
		time.Sleep(10 * time.Millisecond)
	}
	svc.Streams.Wake(testExporterKey)
	if err := waitStatusEnd(t, done); status.Code(err) != codes.Unavailable {
		t.Fatalf("Status ended with %v, want Unavailable", err)
	}
}

// The lease, not the exporter's status.leaseRef, says which lease an exporter
// serves: the exporter reconciler copies an assignment into leaseRef only later,
// and a transfer to another client leaves the exporter untouched.
func TestStatusStreamFollowsItsLease(t *testing.T) {
	update := func(change func(*jumpstarterdevv1alpha1.Lease)) func(client.Client, *jumpstarterdevv1alpha1.Lease) error {
		return func(store client.Client, lease *jumpstarterdevv1alpha1.Lease) error {
			change(lease)
			return store.Update(context.Background(), lease)
		}
	}
	cases := map[string]struct {
		unassigned bool // the lease starts out waiting for an exporter
		change     func(client.Client, *jumpstarterdevv1alpha1.Lease) error
		want       func(*pb.StatusResponse) bool
	}{
		"assigned": {
			unassigned: true,
			change: update(func(l *jumpstarterdevv1alpha1.Lease) {
				l.Status.ExporterRef = &corev1.LocalObjectReference{Name: "test-exporter"}
			}),
			want: func(r *pb.StatusResponse) bool { return r.GetLeased() && r.GetLeaseName() == "a" },
		},
		"transferred to another client": {
			change: update(func(l *jumpstarterdevv1alpha1.Lease) { l.Spec.ClientRef.Name = "second-client" }),
			want:   func(r *pb.StatusResponse) bool { return r.GetClientName() == "second-client" },
		},
		"ended": {
			change: update(func(l *jumpstarterdevv1alpha1.Lease) { l.Status.Ended = true }),
			want:   func(r *pb.StatusResponse) bool { return !r.GetLeased() },
		},
		"deleted": {
			change: func(store client.Client, lease *jumpstarterdevv1alpha1.Lease) error {
				return store.Delete(context.Background(), lease)
			},
			want: func(r *pb.StatusResponse) bool { return !r.GetLeased() },
		},
	}
	for name, tc := range cases {
		t.Run(name, func(t *testing.T) {
			lease := assignedTestLease("a", "first-client")
			if tc.unassigned {
				lease.Status.ExporterRef = nil
			}
			svc, store := leaseHooksService(t, jumpstarterdevv1alpha1.ExporterStatus{}, lease)
			stream := &capturingStatusStream{ctx: exporterRPCContext(t.Context()), sent: make(chan *pb.StatusResponse, 2)}
			startStatus(svc, stream)
			if first := nextStatus(t, stream.sent); first.GetLeased() == tc.unassigned {
				t.Fatalf("first snapshot %v, want leased = %v", first, !tc.unassigned)
			}
			if err := store.Get(context.Background(), client.ObjectKeyFromObject(lease), lease); err != nil {
				t.Fatal(err)
			}
			if err := tc.change(store, lease); err != nil {
				t.Fatal(err)
			}
			svc.Streams.Wake(testExporterKey)
			if resp := nextStatus(t, stream.sent); !tc.want(resp) {
				t.Fatalf("snapshot after the lease changed: %v", resp)
			}
		})
	}
}

// The tests above wake the streams themselves. Here the exporter controller
// does, on a manager's informers.
var _ = Describe("Status stream served by a running manager", func() {
	It("follows the exporter and its lease, and ends once the exporter is deleted", func() {
		mgr, err := ctrl.NewManager(cfg, ctrl.Options{
			Scheme:     scheme.Scheme,
			Metrics:    metricsserver.Options{BindAddress: "0"},
			Cache:      cache.Options{DefaultNamespaces: map[string]cache.Config{"default": {}}},
			Controller: config.Controller{SkipNameValidation: new(true)},
		})
		Expect(err).NotTo(HaveOccurred())
		Expect(mgr.GetFieldIndexer().IndexField(ctx, &jumpstarterdevv1alpha1.Lease{},
			leaseAssignedExporterField, leaseAssignedExporter)).To(Succeed())
		signer, err := oidc.NewSignerFromSeed([]byte("manager"), "https://example.com", "dummy")
		Expect(err).NotTo(HaveOccurred())
		streams := controller.NewExporterStreams()
		Expect((&controller.ExporterReconciler{
			Client: mgr.GetClient(), Scheme: mgr.GetScheme(), Signer: signer, Streams: streams,
		}).SetupWithManager(mgr)).To(Succeed())
		mgrCtx, stopManager := context.WithCancel(ctx)
		mgrDone := make(chan error, 1)
		go func() { mgrDone <- mgr.Start(mgrCtx) }()
		DeferCleanup(func() {
			stopManager()
			Expect(<-mgrDone).To(Succeed())
		})
		Expect(mgr.GetCache().WaitForCacheSync(mgrCtx)).To(BeTrue())

		exporter := &jumpstarterdevv1alpha1.Exporter{
			ObjectMeta: metav1.ObjectMeta{Name: "informer-exporter", Namespace: "default"},
		}
		Expect(k8sClient.Create(ctx, exporter)).To(Succeed())
		DeferCleanup(func() {
			Expect(client.IgnoreNotFound(k8sClient.Delete(ctx, exporter))).To(Succeed())
		})
		key := client.ObjectKeyFromObject(exporter)
		Eventually(func() error { return mgr.GetCache().Get(ctx, key, exporter) }).WithTimeout(10 * time.Second).Should(Succeed())

		svc := &ControllerService{
			Client:  k8sClient,
			Cache:   mgr.GetCache(),
			Streams: streams,
			Authn:   &passingAuthenticator{userName: "test-user"},
			Authz:   passingAuthorizer{},
			Attr:    &exporterAttributesGetter{namespace: "default", name: exporter.Name},
			// Or a heartbeat could stand in for the informer event a step waits for.
			StatusHeartbeatInterval: time.Hour,
		}
		streamCtx, endStream := context.WithCancel(exporterRPCContext(ctx))
		DeferCleanup(endStream)
		stream := &capturingStatusStream{ctx: streamCtx, sent: make(chan *pb.StatusResponse, 10)}
		done := startStatus(svc, stream)
		receives := func(what any) {
			GinkgoHelper()
			Eventually(stream.sent).WithTimeout(10 * time.Second).Should(Receive(what))
		}
		receives(WithTransform((*pb.StatusResponse).GetLeased, BeFalse()))

		Expect(k8sClient.Status().Patch(ctx, exporter, client.RawPatch(types.MergePatchType,
			[]byte(`{"status":{"leaseHooks":{"leaseRef":{"name":"recorded"},"leaseUID":"recorded-uid"}}}`)))).To(Succeed())
		receives(WithTransform(func(r *pb.StatusResponse) string { return r.GetLeaseHooks().GetLeaseName() }, Equal("recorded")))

		lease := &jumpstarterdevv1alpha1.Lease{
			ObjectMeta: metav1.ObjectMeta{Name: "informer-lease", Namespace: "default"},
			Spec: jumpstarterdevv1alpha1.LeaseSpec{
				ClientRef: corev1.LocalObjectReference{Name: "informer-client"},
				Selector:  metav1.LabelSelector{MatchLabels: map[string]string{"informer": "true"}},
			},
		}
		Expect(k8sClient.Create(ctx, lease)).To(Succeed())
		DeferCleanup(func() {
			Expect(client.IgnoreNotFound(k8sClient.Delete(ctx, lease))).To(Succeed())
		})
		lease.Status.ExporterRef = &corev1.LocalObjectReference{Name: exporter.Name}
		Expect(k8sClient.Status().Update(ctx, lease)).To(Succeed())
		receives(WithTransform((*pb.StatusResponse).GetLeaseName, Equal("informer-lease")))

		lease.Status.Ended = true
		Expect(k8sClient.Status().Update(ctx, lease)).To(Succeed())
		receives(WithTransform((*pb.StatusResponse).GetLeased, BeFalse()))

		Expect(k8sClient.Delete(ctx, exporter)).To(Succeed())
		Eventually(done).WithTimeout(10 * time.Second).
			Should(Receive(WithTransform(status.Code, Equal(codes.Unavailable))))
	})
})
