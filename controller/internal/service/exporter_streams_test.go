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
	toolscache "k8s.io/client-go/tools/cache"
	"sigs.k8s.io/controller-runtime/pkg/cache"
	"sigs.k8s.io/controller-runtime/pkg/cache/informertest"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"
	"sigs.k8s.io/controller-runtime/pkg/controller/controllertest"

	jumpstarterdevv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/v1alpha1"
	pb "github.com/jumpstarter-dev/jumpstarter/controller/internal/protocol/jumpstarter/v1"
)

// statusTestCache is the manager's cache as Status uses it: reads come from a
// fake client's store, and the test fires the Exporter informer's events.
type statusTestCache struct {
	*informertest.FakeInformers
	store client.Reader
}

func (c statusTestCache) Get(ctx context.Context, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
	return c.store.Get(ctx, key, obj, opts...)
}

func (c statusTestCache) List(ctx context.Context, list client.ObjectList, opts ...client.ListOption) error {
	return c.store.List(ctx, list, opts...)
}

// streamExporters gives svc a cache that reads from store and registers the
// Status streams' event handler on its Exporter informer, as Start does. The
// returned informer fires events to that handler.
func streamExporters(t *testing.T, svc *ControllerService, store client.Reader) *controllertest.FakeInformer {
	t.Helper()
	informers := &informertest.FakeInformers{Scheme: svc.Client.Scheme()}
	svc.Cache = statusTestCache{FakeInformers: informers, store: store}
	if err := svc.watchExporters(context.Background()); err != nil {
		t.Fatal(err)
	}
	informer, err := informers.FakeInformerFor(context.Background(), &jumpstarterdevv1alpha1.Exporter{})
	if err != nil {
		t.Fatal(err)
	}
	return informer
}

// updateExporter changes test-exporter's status in store, then fires the
// informer's Update event: a real informer updates its store before it calls
// the handlers.
func updateExporter(
	store client.Client, informer *controllertest.FakeInformer, change func(*jumpstarterdevv1alpha1.Exporter),
) error {
	ctx := context.Background()
	var exporter jumpstarterdevv1alpha1.Exporter
	if err := store.Get(ctx, client.ObjectKey{Namespace: "default", Name: "test-exporter"}, &exporter); err != nil {
		return err
	}
	old := exporter.DeepCopy()
	change(&exporter)
	// A merge patch, like the Status heartbeats it may run alongside.
	if err := store.Status().Patch(ctx, &exporter, client.MergeFrom(old)); err != nil {
		return err
	}
	informer.Update(old, &exporter)
	return nil
}

func assignLease(name string) func(*jumpstarterdevv1alpha1.Exporter) {
	return func(e *jumpstarterdevv1alpha1.Exporter) {
		e.Status.LeaseRef = &corev1.LocalObjectReference{Name: name}
	}
}

func unassignLease(e *jumpstarterdevv1alpha1.Exporter) { e.Status.LeaseRef = nil }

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

// An update can land after a stream subscribes and before its first read of
// the exporter returns. The stream must still send it, although the read in
// flight when the event fires returns the state from before it.
func TestStatusStreamSendsUpdateRacingFirstRead(t *testing.T) {
	svc, store := leaseHooksService(t, jumpstarterdevv1alpha1.ExporterStatus{}, assignedTestLease("a", "client-a"))
	var informer *controllertest.FakeInformer
	var raced atomic.Bool
	reads := interceptor.NewClient(store, interceptor.Funcs{
		Get: func(ctx context.Context, c client.WithWatch, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
			if err := c.Get(ctx, key, obj, opts...); err != nil {
				return err
			}
			if _, ok := obj.(*jumpstarterdevv1alpha1.Exporter); ok && raced.CompareAndSwap(false, true) {
				if err := updateExporter(store, informer, assignLease("a")); err != nil {
					t.Error(err)
				}
			}
			return nil
		},
	})
	informer = streamExporters(t, svc, reads)

	ctx, cancel := context.WithCancel(exporterRPCContext(context.Background()))
	defer cancel()
	stream := &capturingStatusStream{ctx: ctx, sent: make(chan *pb.StatusResponse, 2)}
	done := startStatus(svc, stream)

	if first := nextStatus(t, stream.sent); first.GetLeased() {
		t.Fatalf("first snapshot %v, want the unleased state the first read returned", first)
	}
	if second := nextStatus(t, stream.sent); second.GetLeaseName() != "a" {
		t.Fatalf("second snapshot %v, want lease a", second)
	}
	cancel()
	if err := waitStatusEnd(t, done); err != nil {
		t.Fatalf("Status: %v", err)
	}
}

// A stream stuck in Send must not hold up the informer's handler, which every
// stream shares. Once unstuck, the stream sends the latest state instead of
// replaying the updates it missed.
func TestStatusStreamStuckInSendKeepsOnlyLatestState(t *testing.T) {
	svc, store := leaseHooksService(t, jumpstarterdevv1alpha1.ExporterStatus{})
	informer := streamExporters(t, svc, store)

	ctx, cancel := context.WithCancel(exporterRPCContext(context.Background()))
	defer cancel()
	const updates = 100
	stream := &gatedStatusStream{ctx: ctx, sent: make(chan *pb.StatusResponse, updates+1), gate: make(chan struct{})}
	done := startStatus(svc, stream)
	nextStatus(t, stream.sent) // the first snapshot, whose Send is now stuck

	fired := make(chan error, 1)
	go func() {
		for i := range updates {
			record := func(e *jumpstarterdevv1alpha1.Exporter) {
				e.Status.LeaseHooks = &jumpstarterdevv1alpha1.ExporterLeaseHooks{
					LeaseRef: corev1.LocalObjectReference{Name: fmt.Sprintf("lease-%d", i)},
				}
			}
			if err := updateExporter(store, informer, record); err != nil {
				fired <- err
				return
			}
		}
		fired <- nil
	}()
	select {
	case err := <-fired:
		if err != nil {
			t.Fatal(err)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("the informer's handler blocked behind a stream stuck in Send")
	}

	stream.gate <- struct{}{}
	want := fmt.Sprintf("lease-%d", updates-1)
	if got := nextStatus(t, stream.sent).GetLeaseHooks().GetLeaseName(); got != want {
		t.Fatalf("after Send came unstuck the stream sent lease hooks of %q, want the latest, %q", got, want)
	}
	// That Send is stuck too, until the stream's context ends and fails it.
	cancel()
	if err := waitStatusEnd(t, done); !errors.Is(err, context.Canceled) {
		t.Fatalf("Status ended with %v, want the failed Send's %v", err, context.Canceled)
	}
}

// An exporter that reconnects before its old stream has ended has two streams
// for a while. Both get updates, and the old one ending must not unsubscribe
// the new one.
func TestOverlappingStatusStreams(t *testing.T) {
	svc, store := leaseHooksService(t, jumpstarterdevv1alpha1.ExporterStatus{}, assignedTestLease("a", "client-a"))
	informer := streamExporters(t, svc, store)

	oldCtx, endOld := context.WithCancel(exporterRPCContext(context.Background()))
	defer endOld()
	newCtx, endNew := context.WithCancel(exporterRPCContext(context.Background()))
	defer endNew()
	oldStream := &capturingStatusStream{ctx: oldCtx, sent: make(chan *pb.StatusResponse, 2)}
	newStream := &capturingStatusStream{ctx: newCtx, sent: make(chan *pb.StatusResponse, 2)}
	oldDone := startStatus(svc, oldStream)
	nextStatus(t, oldStream.sent)
	newDone := startStatus(svc, newStream)
	nextStatus(t, newStream.sent)

	if err := updateExporter(store, informer, assignLease("a")); err != nil {
		t.Fatal(err)
	}
	for name, stream := range map[string]*capturingStatusStream{"old": oldStream, "new": newStream} {
		if resp := nextStatus(t, stream.sent); resp.GetLeaseName() != "a" {
			t.Fatalf("%s stream sent %v, want lease a", name, resp)
		}
	}

	endOld()
	if err := waitStatusEnd(t, oldDone); err != nil {
		t.Fatalf("old stream: %v", err)
	}
	if err := updateExporter(store, informer, unassignLease); err != nil {
		t.Fatal(err)
	}
	if resp := nextStatus(t, newStream.sent); resp.GetLeased() {
		t.Fatalf("new stream sent %v after the old one ended, want the lease gone", resp)
	}
	endNew()
	if err := waitStatusEnd(t, newDone); err != nil {
		t.Fatalf("new stream: %v", err)
	}
}

// Streams end at any moment, also while the informer is delivering to them.
// Delivery must not fail on a stream that has gone, and the exporter's
// remaining stream keeps getting updates. The race detector, which make test
// enables, checks the subscriptions are synchronized.
func TestStatusStreamsEndingDuringDelivery(t *testing.T) {
	svc, store := leaseHooksService(t, jumpstarterdevv1alpha1.ExporterStatus{})
	informer := streamExporters(t, svc, store)

	keptCtx, endKept := context.WithCancel(exporterRPCContext(context.Background()))
	defer endKept()
	kept := &capturingStatusStream{ctx: keptCtx, sent: make(chan *pb.StatusResponse, 1000)}
	keptDone := startStatus(svc, kept)
	nextStatus(t, kept.sent)

	stop := make(chan struct{})
	delivering := make(chan error, 1)
	go func() {
		for i := 0; ; i++ {
			select {
			case <-stop:
				delivering <- nil
				return
			default:
			}
			record := func(e *jumpstarterdevv1alpha1.Exporter) {
				e.Status.LeaseHooks = &jumpstarterdevv1alpha1.ExporterLeaseHooks{
					LeaseRef: corev1.LocalObjectReference{Name: fmt.Sprintf("lease-%d", i%2)},
				}
			}
			if err := updateExporter(store, informer, record); err != nil {
				delivering <- err
				return
			}
		}
	}()

	var streams sync.WaitGroup
	for range 20 {
		streams.Go(func() {
			ctx, cancel := context.WithCancel(exporterRPCContext(context.Background()))
			stream := &gatedStatusStream{ctx: ctx, sent: make(chan *pb.StatusResponse, 1), gate: make(chan struct{})}
			done := startStatus(svc, stream)
			select {
			case <-stream.sent:
			case <-time.After(5 * time.Second):
				t.Error("timed out waiting for a StatusResponse")
			}
			cancel()
			select {
			case err := <-done:
				// The stream was cancelled inside Send, which reports it.
				if !errors.Is(err, context.Canceled) {
					t.Errorf("Status ended with %v, want context.Canceled", err)
				}
			case <-time.After(5 * time.Second):
				t.Error("Status did not end")
			}
		})
	}
	streams.Wait()
	close(stop)
	if err := <-delivering; err != nil {
		t.Fatal(err)
	}

	final := func(e *jumpstarterdevv1alpha1.Exporter) {
		e.Status.LeaseHooks = &jumpstarterdevv1alpha1.ExporterLeaseHooks{
			LeaseRef: corev1.LocalObjectReference{Name: "final"},
		}
	}
	if err := updateExporter(store, informer, final); err != nil {
		t.Fatal(err)
	}
	for nextStatus(t, kept.sent).GetLeaseHooks().GetLeaseName() != "final" {
	}
	endKept()
	if err := waitStatusEnd(t, keptDone); err != nil {
		t.Fatalf("Status: %v", err)
	}
}

// A stream ends once its exporter is deleted or replaced by a new exporter
// with the same name, which the informer reports as an update of the old one
// when it relists. It ends with Unavailable, so the exporter reconnects and
// authentication decides: a deleted exporter fails it, and the replacement
// gets a stream of its own if the credential authenticates it.
func TestStatusStreamEndsWhenExporterIsDeleted(t *testing.T) {
	type removal func(*ControllerService, client.Client, *controllertest.FakeInformer, *jumpstarterdevv1alpha1.Exporter) error
	cases := map[string]removal{
		"deleted": func(_ *ControllerService, store client.Client, informer *controllertest.FakeInformer, exporter *jumpstarterdevv1alpha1.Exporter) error {
			if err := store.Delete(context.Background(), exporter); err != nil {
				return err
			}
			informer.Delete(exporter)
			return nil
		},
		// A deletion the informer's watch missed reaches the handler as a
		// tombstone when the informer relists. The fake informer delivers only
		// objects, so the test hands the tombstone to the handler itself.
		"deleted while unwatched": func(svc *ControllerService, store client.Client, _ *controllertest.FakeInformer, exporter *jumpstarterdevv1alpha1.Exporter) error {
			if err := store.Delete(context.Background(), exporter); err != nil {
				return err
			}
			svc.exporterStreams.OnDelete(toolscache.DeletedFinalStateUnknown{Key: "default/test-exporter", Obj: exporter})
			return nil
		},
		"recreated": func(_ *ControllerService, store client.Client, informer *controllertest.FakeInformer, exporter *jumpstarterdevv1alpha1.Exporter) error {
			if err := store.Delete(context.Background(), exporter); err != nil {
				return err
			}
			replacement := exporter.DeepCopy()
			replacement.UID = "replacement-uid"
			replacement.ResourceVersion = ""
			if err := store.Create(context.Background(), replacement); err != nil {
				return err
			}
			informer.Update(exporter, replacement)
			return nil
		},
	}
	for name, remove := range cases {
		t.Run(name, func(t *testing.T) {
			svc, store := leaseHooksService(t, jumpstarterdevv1alpha1.ExporterStatus{})
			informer := streamExporters(t, svc, store)
			ctx, cancel := context.WithCancel(exporterRPCContext(context.Background()))
			defer cancel()
			stream := &capturingStatusStream{ctx: ctx, sent: make(chan *pb.StatusResponse, 1)}
			done := startStatus(svc, stream)
			nextStatus(t, stream.sent)

			var exporter jumpstarterdevv1alpha1.Exporter
			if err := store.Get(ctx, client.ObjectKey{Namespace: "default", Name: "test-exporter"}, &exporter); err != nil {
				t.Fatal(err)
			}
			if err := remove(svc, store, informer, &exporter); err != nil {
				t.Fatal(err)
			}
			if err := waitStatusEnd(t, done); status.Code(err) != codes.Unavailable {
				t.Fatalf("Status ended with %v, want Unavailable", err)
			}
		})
	}
}

// Authentication reads the exporter from the API server, the stream reads it
// from the cache, and the cache can lag behind: an exporter created a moment
// ago may be missing from it, and one recreated a moment ago may still be its
// predecessor, with another UID. The stream must neither send the
// predecessor's state nor tell the exporter it is gone: it ends with
// Unavailable, and the exporter reconnects and authenticates again.
func TestStatusStreamEndsRetryablyWhenCacheLags(t *testing.T) {
	cases := map[string][]client.Object{
		"not cached yet": nil,
		"predecessor cached": {
			&jumpstarterdevv1alpha1.Exporter{
				ObjectMeta: metav1.ObjectMeta{Name: "test-exporter", Namespace: "default", UID: "predecessor-uid"},
				Status:     jumpstarterdevv1alpha1.ExporterStatus{LeaseRef: &corev1.LocalObjectReference{Name: "b"}},
			},
		},
	}
	for name, cached := range cases {
		t.Run(name, func(t *testing.T) {
			svc, _ := leaseHooksService(t, jumpstarterdevv1alpha1.ExporterStatus{}, assignedTestLease("b", "predecessor-client"))
			streamExporters(t, svc, fake.NewClientBuilder().WithScheme(svc.Client.Scheme()).WithObjects(cached...).Build())
			ctx, cancel := context.WithCancel(exporterRPCContext(context.Background()))
			defer cancel()
			stream := &capturingStatusStream{ctx: ctx, sent: make(chan *pb.StatusResponse, 1)}
			done := startStatus(svc, stream)
			select {
			case resp := <-stream.sent:
				t.Fatalf("sent %v, although the cache does not hold the exporter that authenticated", resp)
			case err := <-done:
				if status.Code(err) != codes.Unavailable {
					t.Fatalf("Status ended with %v, want Unavailable", err)
				}
			case <-time.After(5 * time.Second):
				t.Fatal("Status did not end")
			}
		})
	}
}

// A lease change that leaves the exporter untouched, such as a transfer to
// another client, reaches the exporter with its next update, which is usually
// a lastSeen heartbeat. So every exporter update must re-read the lease.
func TestStatusStreamRereadsLeaseOnHeartbeat(t *testing.T) {
	lease := assignedTestLease("a", "first-client")
	svc, store := leaseHooksService(t, jumpstarterdevv1alpha1.ExporterStatus{
		LeaseRef: &corev1.LocalObjectReference{Name: "a"},
	}, lease)
	informer := streamExporters(t, svc, store)
	ctx, cancel := context.WithCancel(exporterRPCContext(context.Background()))
	defer cancel()
	stream := &capturingStatusStream{ctx: ctx, sent: make(chan *pb.StatusResponse, 2)}
	done := startStatus(svc, stream)
	if resp := nextStatus(t, stream.sent); resp.GetClientName() != "first-client" {
		t.Fatalf("first snapshot %v, want first-client", resp)
	}

	if err := store.Get(ctx, client.ObjectKeyFromObject(lease), lease); err != nil {
		t.Fatal(err)
	}
	lease.Spec.ClientRef.Name = "second-client"
	if err := store.Update(ctx, lease); err != nil {
		t.Fatal(err)
	}
	heartbeat := func(e *jumpstarterdevv1alpha1.Exporter) {
		e.Status.LastSeen = metav1.NewTime(e.Status.LastSeen.Add(time.Second))
	}
	if err := updateExporter(store, informer, heartbeat); err != nil {
		t.Fatal(err)
	}
	if resp := nextStatus(t, stream.sent); resp.GetClientName() != "second-client" {
		t.Fatalf("snapshot after the heartbeat %v, want second-client", resp)
	}
	cancel()
	if err := waitStatusEnd(t, done); err != nil {
		t.Fatalf("Status: %v", err)
	}
}

// The tests above fire a fake informer's events themselves, after changing
// its store as a real informer would. This one runs Status on a real informer
// cache, which shows what they assume of one: an update is in the cache by the
// time the handler hears of it, and a deletion reaches the handler.
var _ = Describe("Status stream on an informer cache", func() {
	It("sends the exporter's updates and ends once it is deleted", func() {
		informers, err := cache.New(cfg, cache.Options{
			Scheme:            scheme.Scheme,
			DefaultNamespaces: map[string]cache.Config{"default": {}},
		})
		Expect(err).NotTo(HaveOccurred())
		cacheCtx, stopCache := context.WithCancel(ctx)
		cacheDone := make(chan error, 1)
		go func() { cacheDone <- informers.Start(cacheCtx) }()
		DeferCleanup(func() {
			stopCache()
			Expect(<-cacheDone).To(Succeed())
		})
		Expect(informers.WaitForCacheSync(cacheCtx)).To(BeTrue())

		exporter := &jumpstarterdevv1alpha1.Exporter{
			ObjectMeta: metav1.ObjectMeta{Name: "informer-exporter", Namespace: "default"},
		}
		Expect(k8sClient.Create(ctx, exporter)).To(Succeed())
		DeferCleanup(func() {
			Expect(client.IgnoreNotFound(k8sClient.Delete(ctx, exporter))).To(Succeed())
		})
		svc := &ControllerService{
			Client: k8sClient,
			Cache:  informers,
			Authn:  &passingAuthenticator{userName: "test-user"},
			Authz:  passingAuthorizer{},
			Attr:   &exporterAttributesGetter{namespace: "default", name: exporter.Name},
			// A heartbeat patch refreshes the stream's own copy of the exporter,
			// so keep heartbeats out of the way of what the informer delivers.
			StatusHeartbeatInterval: time.Hour,
		}
		Expect(svc.watchExporters(cacheCtx)).To(Succeed())

		streamCtx, endStream := context.WithCancel(exporterRPCContext(ctx))
		DeferCleanup(endStream)
		stream := &capturingStatusStream{ctx: streamCtx, sent: make(chan *pb.StatusResponse, 10)}
		done := startStatus(svc, stream)
		Eventually(stream.sent).WithTimeout(10 * time.Second).Should(Receive())

		original := client.MergeFrom(exporter.DeepCopy())
		exporter.Status.LeaseHooks = &jumpstarterdevv1alpha1.ExporterLeaseHooks{
			LeaseRef: corev1.LocalObjectReference{Name: "recorded"}, LeaseUID: "recorded-uid",
		}
		Expect(k8sClient.Status().Patch(ctx, exporter, original)).To(Succeed())
		leaseHooks := func(r *pb.StatusResponse) string { return r.GetLeaseHooks().GetLeaseName() }
		Eventually(stream.sent).WithTimeout(10 * time.Second).
			Should(Receive(WithTransform(leaseHooks, Equal("recorded"))))

		Expect(k8sClient.Delete(ctx, exporter)).To(Succeed())
		Eventually(done).WithTimeout(10 * time.Second).
			Should(Receive(WithTransform(status.Code, Equal(codes.Unavailable))))
	})
})
