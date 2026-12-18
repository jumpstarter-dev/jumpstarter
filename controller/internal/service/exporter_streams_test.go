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
	"testing/synctest"
	"time"

	. "github.com/onsi/ginkgo/v2"
	. "github.com/onsi/gomega"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/meta"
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
	"sigs.k8s.io/controller-runtime/pkg/reconcile"

	jumpstarterdevv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/v1alpha1"
	"github.com/jumpstarter-dev/jumpstarter/controller/internal/controller"
	"github.com/jumpstarter-dev/jumpstarter/controller/internal/oidc"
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

// streamExporters gives svc what its Status streams need: a count of the open
// ones, and a cache that reads from store with the streams' event handlers
// registered on its Exporter and Lease informers, as Start does. The returned
// informer fires Exporter events to its handler; leaseInformer returns the
// Lease one.
func streamExporters(t *testing.T, svc *ControllerService, store client.Reader) *controllertest.FakeInformer {
	t.Helper()
	svc.Connections = controller.NewExporterConnections()
	informers := &informertest.FakeInformers{Scheme: svc.Client.Scheme()}
	svc.Cache = statusTestCache{FakeInformers: informers, store: store}
	if err := svc.watchStatusSources(context.Background()); err != nil {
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
	// A merge patch, like the Status stream's own write as it connects.
	if err := store.Status().Patch(ctx, &exporter, client.MergeFrom(old)); err != nil {
		return err
	}
	informer.Update(old, &exporter)
	return nil
}

func leaseInformer(t *testing.T, svc *ControllerService) *controllertest.FakeInformer {
	t.Helper()
	informer, err := svc.Cache.(statusTestCache).FakeInformerFor(context.Background(), &jumpstarterdevv1alpha1.Lease{})
	if err != nil {
		t.Fatal(err)
	}
	return informer
}

// updateLease changes lease a in store, then fires the Lease informer's Update
// event, as a real informer would.
func updateLease(
	store client.Client, informer *controllertest.FakeInformer, change func(*jumpstarterdevv1alpha1.Lease),
) error {
	var lease jumpstarterdevv1alpha1.Lease
	if err := store.Get(context.Background(), client.ObjectKey{Namespace: "default", Name: "a"}, &lease); err != nil {
		return err
	}
	old := lease.DeepCopy()
	change(&lease)
	if err := store.Update(context.Background(), &lease); err != nil {
		return err
	}
	informer.Update(old, &lease)
	return nil
}

// recordLeaseHooks sets the exporter's lease hook record to one for the named
// lease: a change to the exporter that its Status snapshot shows.
func recordLeaseHooks(name string) func(*jumpstarterdevv1alpha1.Exporter) {
	return func(e *jumpstarterdevv1alpha1.Exporter) {
		e.Status.LeaseHooks = &jumpstarterdevv1alpha1.ExporterLeaseHooks{
			LeaseRef: corev1.LocalObjectReference{Name: name},
		}
	}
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

// An update can land after a stream subscribes and before its first read of
// the exporter returns. The stream must still send it, although the read in
// flight when the event fires returns the state from before it.
func TestStatusStreamSendsUpdateRacingFirstRead(t *testing.T) {
	svc, store := leaseHooksService(t, jumpstarterdevv1alpha1.ExporterStatus{})
	var informer *controllertest.FakeInformer
	var raced atomic.Bool
	reads := interceptor.NewClient(store, interceptor.Funcs{
		Get: func(ctx context.Context, c client.WithWatch, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
			if err := c.Get(ctx, key, obj, opts...); err != nil {
				return err
			}
			if _, ok := obj.(*jumpstarterdevv1alpha1.Exporter); ok && raced.CompareAndSwap(false, true) {
				if err := updateExporter(store, informer, recordLeaseHooks("a")); err != nil {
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

	if first := nextStatus(t, stream.sent); first.GetLeaseHooks().GetLeaseName() != "" {
		t.Fatalf("first snapshot %v, want the empty record the first read returned", first)
	}
	if second := nextStatus(t, stream.sent); second.GetLeaseHooks().GetLeaseName() != "a" {
		t.Fatalf("second snapshot %v, want the record of lease a", second)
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
			if err := updateExporter(store, informer, recordLeaseHooks(fmt.Sprintf("lease-%d", i))); err != nil {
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
	svc, store := leaseHooksService(t, jumpstarterdevv1alpha1.ExporterStatus{})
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

	if err := updateExporter(store, informer, recordLeaseHooks("a")); err != nil {
		t.Fatal(err)
	}
	for name, stream := range map[string]*capturingStatusStream{"old": oldStream, "new": newStream} {
		if resp := nextStatus(t, stream.sent); resp.GetLeaseHooks().GetLeaseName() != "a" {
			t.Fatalf("%s stream sent %v, want the record of lease a", name, resp)
		}
	}

	endOld()
	if err := waitStatusEnd(t, oldDone); err != nil {
		t.Fatalf("old stream: %v", err)
	}
	if err := updateExporter(store, informer, recordLeaseHooks("b")); err != nil {
		t.Fatal(err)
	}
	if resp := nextStatus(t, newStream.sent); resp.GetLeaseHooks().GetLeaseName() != "b" {
		t.Fatalf("new stream sent %v after the old one ended, want the record of lease b", resp)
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
			if err := updateExporter(store, informer, recordLeaseHooks(fmt.Sprintf("lease-%d", i%2))); err != nil {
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

	if err := updateExporter(store, informer, recordLeaseHooks("final")); err != nil {
		t.Fatal(err)
	}
	for nextStatus(t, kept.sent).GetLeaseHooks().GetLeaseName() != "final" {
	}
	endKept()
	if err := waitStatusEnd(t, keptDone); err != nil {
		t.Fatalf("Status: %v", err)
	}
}

// A stream ends once the API server no longer holds its exporter: it was
// deleted, or replaced by a new exporter with the same name, which the
// informer reports as an update of the old one when it relists. It ends with
// Unavailable, so the exporter reconnects and authentication decides: a
// deleted exporter fails it, and the replacement gets a stream of its own if
// the credential authenticates it.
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
		// objects, so the test hands the tombstone to the handler Start
		// registers itself.
		"deleted while unwatched": func(svc *ControllerService, store client.Client, _ *controllertest.FakeInformer, exporter *jumpstarterdevv1alpha1.Exporter) error {
			if err := store.Delete(context.Background(), exporter); err != nil {
				return err
			}
			svc.exporterStreams.handler(eventExporter).OnDelete(toolscache.DeletedFinalStateUnknown{Key: "default/test-exporter", Obj: exporter})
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

// A Status stream counts as an open connection for as long as it runs, so the
// exporter reconciler keeps the exporter online through it and marks it
// offline once it has ended. The reconciler's own tests own the timing.
func TestStatusStreamKeepsItsExporterOnline(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		svc, store := leaseHooksService(t, jumpstarterdevv1alpha1.ExporterStatus{})
		streamExporters(t, svc, store)
		online := exporterOnline(t, svc, store)

		ctx, cancel := context.WithCancel(exporterRPCContext(context.Background()))
		defer cancel()
		stream := &capturingStatusStream{ctx: ctx, sent: make(chan *pb.StatusResponse, 1)}
		done := startStatus(svc, stream)
		nextStatus(t, stream.sent)
		time.Sleep(time.Hour)
		if !online() {
			t.Fatal("offline while its Status stream is open")
		}
		cancel()
		if err := waitStatusEnd(t, done); err != nil {
			t.Fatalf("Status: %v", err)
		}
		time.Sleep(time.Minute)
		if online() {
			t.Fatal("online a minute after its stream ended")
		}
	})
}

// The patch a Status stream makes as it connects wakes the exporter reconciler,
// and nothing repeats it, so a stream whose patch fails ends for the exporter
// to reconnect and try again. Until then the stream is no contact, so the
// attempt does not keep the exporter online.
func TestStatusStreamEndsWhenItsConnectIsNotRecorded(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		exporterStatus := jumpstarterdevv1alpha1.ExporterStatus{
			LastSeen:            metav1.NewTime(time.Now().Add(-time.Hour)),
			ExporterStatusValue: jumpstarterdevv1alpha1.ExporterStatusAvailable,
		}
		meta.SetStatusCondition(&exporterStatus.Conditions, metav1.Condition{
			Type: string(jumpstarterdevv1alpha1.ExporterConditionTypeOnline), Status: metav1.ConditionTrue, Reason: "Seen",
		})
		svc, store := leaseHooksService(t, exporterStatus)
		streamExporters(t, svc, store)
		online := exporterOnline(t, svc, store)
		// This controller starts serving and gives the exporter a minute to
		// reconnect.
		if !online() {
			t.Fatal("offline before it had time to reconnect")
		}
		time.Sleep(time.Minute)
		svc.Client = interceptor.NewClient(store, interceptor.Funcs{
			SubResourcePatch: func(context.Context, client.Client, string, client.Object, client.Patch, ...client.SubResourcePatchOption) error {
				return errors.New("the API server is unavailable")
			},
		})

		ctx, cancel := context.WithCancel(exporterRPCContext(context.Background()))
		defer cancel()
		stream := &capturingStatusStream{ctx: ctx, sent: make(chan *pb.StatusResponse, 1)}
		if err := waitStatusEnd(t, startStatus(svc, stream)); status.Code(err) != codes.Unavailable {
			t.Fatalf("Status ended with %v, want Unavailable", err)
		}
		if online() {
			t.Fatal("online through a connect that was not recorded")
		}
	})
}

// An exporter that reconnects races the other writers of its status: the
// exporter reconciler marking it lost, and the exporter reporting its status.
// None of them lands over a write made after its own read, so the exporter
// ends online with the status it reported.
func TestExporterStatusWritesRacingItsReconnect(t *testing.T) {
	// lost is test-exporter a minute after this controller started serving:
	// last seen an hour ago, with no stream open, and still online until the
	// reconciler runs.
	lost := func(t *testing.T) (*ControllerService, client.WithWatch) {
		exporterStatus := jumpstarterdevv1alpha1.ExporterStatus{
			LastSeen:            metav1.NewTime(time.Now().Add(-time.Hour)),
			ExporterStatusValue: jumpstarterdevv1alpha1.ExporterStatusAvailable,
		}
		meta.SetStatusCondition(&exporterStatus.Conditions, metav1.Condition{
			Type: string(jumpstarterdevv1alpha1.ExporterConditionTypeOnline), Status: metav1.ConditionTrue, Reason: "Seen",
		})
		svc, store := leaseHooksService(t, exporterStatus)
		streamExporters(t, svc, store)
		return svc, store
	}

	t.Run("marked offline between the stream's read and its connect", func(t *testing.T) {
		synctest.Test(t, func(t *testing.T) {
			svc, store := lost(t)
			online := exporterOnline(t, svc, store)
			online()
			time.Sleep(time.Minute)
			connecting, proceed := make(chan struct{}), make(chan struct{})
			var once sync.Once
			svc.Client = interceptor.NewClient(store, interceptor.Funcs{
				SubResourcePatch: func(ctx context.Context, c client.Client, sub string, obj client.Object, patch client.Patch, opts ...client.SubResourcePatchOption) error {
					once.Do(func() {
						connecting <- struct{}{}
						<-proceed
					})
					return c.SubResource(sub).Patch(ctx, obj, patch, opts...)
				},
			})

			ctx, cancel := context.WithCancel(exporterRPCContext(context.Background()))
			defer cancel()
			stream := &capturingStatusStream{ctx: ctx, sent: make(chan *pb.StatusResponse, 1)}
			done := startStatus(svc, stream)
			<-connecting
			if online() {
				t.Fatal("online with no stream a minute after this controller started serving")
			}
			close(proceed)
			nextStatus(t, stream.sent)
			if !online() {
				t.Fatal("offline while its Status stream is open")
			}
			cancel()
			if err := waitStatusEnd(t, done); err != nil {
				t.Fatalf("Status: %v", err)
			}
		})
	})

	t.Run("connected between the reconciler's read and its write", func(t *testing.T) {
		synctest.Test(t, func(t *testing.T) {
			svc, store := lost(t)
			var connect func()
			online := exporterOnline(t, svc, interceptor.NewClient(store, interceptor.Funcs{
				SubResourcePatch: func(ctx context.Context, c client.Client, sub string, obj client.Object, patch client.Patch, opts ...client.SubResourcePatchOption) error {
					if connect != nil {
						connect()
						connect = nil
					}
					return c.SubResource(sub).Patch(ctx, obj, patch, opts...)
				},
			}))
			online()
			time.Sleep(time.Minute)

			ctx, cancel := context.WithCancel(exporterRPCContext(context.Background()))
			defer cancel()
			stream := &capturingStatusStream{ctx: ctx, sent: make(chan *pb.StatusResponse, 1)}
			var done <-chan error
			connect = func() {
				done = startStatus(svc, stream)
				nextStatus(t, stream.sent)
			}
			online()
			if done == nil {
				t.Fatal("the reconciler wrote nothing for the stream to connect before")
			}
			if !online() {
				t.Fatal("offline while its Status stream is open")
			}
			cancel()
			if err := waitStatusEnd(t, done); err != nil {
				t.Fatalf("Status: %v", err)
			}
		})
	})

	// A restarted exporter connects over the Offline its predecessor reported
	// as it shut down, and can report its own status meanwhile.
	t.Run("reported as its connect clears Offline", func(t *testing.T) {
		synctest.Test(t, func(t *testing.T) {
			svc, store := leaseHooksService(t, jumpstarterdevv1alpha1.ExporterStatus{
				LastSeen:            metav1.NewTime(time.Now().Add(-time.Hour)),
				ExporterStatusValue: jumpstarterdevv1alpha1.ExporterStatusOffline,
				StatusMessage:       "Exporter shutting down",
			})
			streamExporters(t, svc, store)
			ctx, cancel := context.WithCancel(exporterRPCContext(context.Background()))
			defer cancel()
			patches := 0
			svc.Client = interceptor.NewClient(store, interceptor.Funcs{
				SubResourcePatch: func(pctx context.Context, c client.Client, sub string, obj client.Object, patch client.Patch, opts ...client.SubResourcePatchOption) error {
					// The connect is the first patch, and clearing Offline the second.
					if patches++; patches == 2 {
						if _, err := svc.ReportStatus(ctx, &pb.ReportStatusRequest{Status: pb.ExporterStatus_EXPORTER_STATUS_AVAILABLE}); err != nil {
							return err
						}
					}
					return c.SubResource(sub).Patch(pctx, obj, patch, opts...)
				},
			})

			stream := &capturingStatusStream{ctx: ctx, sent: make(chan *pb.StatusResponse, 1)}
			done := startStatus(svc, stream)
			nextStatus(t, stream.sent)
			var exporter jumpstarterdevv1alpha1.Exporter
			if err := store.Get(ctx, client.ObjectKey{Namespace: "default", Name: "test-exporter"}, &exporter); err != nil {
				t.Fatal(err)
			}
			if exporter.Status.ExporterStatusValue != jumpstarterdevv1alpha1.ExporterStatusAvailable {
				t.Fatalf("status %q, want the %q it reported", exporter.Status.ExporterStatusValue, jumpstarterdevv1alpha1.ExporterStatusAvailable)
			}
			cancel()
			if err := waitStatusEnd(t, done); err != nil {
				t.Fatalf("Status: %v", err)
			}
		})
	})

	// The stream serves only the incarnation that authenticated it: one
	// created under the name while it connects is not its to clear.
	t.Run("replaced as its connect clears Offline", func(t *testing.T) {
		synctest.Test(t, func(t *testing.T) {
			shutDown := jumpstarterdevv1alpha1.ExporterStatus{
				LastSeen:            metav1.NewTime(time.Now().Add(-time.Hour)),
				ExporterStatusValue: jumpstarterdevv1alpha1.ExporterStatusOffline,
				StatusMessage:       "Exporter shutting down",
			}
			svc, store := leaseHooksService(t, shutDown)
			streamExporters(t, svc, store)
			key := client.ObjectKey{Namespace: "default", Name: "test-exporter"}
			patches := 0
			svc.Client = interceptor.NewClient(store, interceptor.Funcs{
				SubResourcePatch: func(ctx context.Context, c client.Client, sub string, obj client.Object, patch client.Patch, opts ...client.SubResourcePatchOption) error {
					// The connect is the first patch, and clearing Offline the second.
					if patches++; patches == 2 {
						var exporter jumpstarterdevv1alpha1.Exporter
						if err := store.Get(ctx, key, &exporter); err != nil {
							return err
						}
						if err := store.Delete(ctx, &exporter); err != nil {
							return err
						}
						replacement := exporter.DeepCopy()
						replacement.UID = "replacement-uid"
						replacement.ResourceVersion = ""
						if err := store.Create(ctx, replacement); err != nil {
							return err
						}
						replacement.Status = shutDown
						if err := store.Status().Update(ctx, replacement); err != nil {
							return err
						}
					}
					return c.SubResource(sub).Patch(ctx, obj, patch, opts...)
				},
			})

			ctx, cancel := context.WithCancel(exporterRPCContext(context.Background()))
			defer cancel()
			stream := &capturingStatusStream{ctx: ctx, sent: make(chan *pb.StatusResponse, 1)}
			if err := waitStatusEnd(t, startStatus(svc, stream)); status.Code(err) != codes.Unavailable {
				t.Fatalf("Status ended with %v, want Unavailable", err)
			}
			var replacement jumpstarterdevv1alpha1.Exporter
			if err := store.Get(ctx, key, &replacement); err != nil {
				t.Fatal(err)
			}
			if replacement.UID != "replacement-uid" || replacement.Status.ExporterStatusValue != jumpstarterdevv1alpha1.ExporterStatusOffline {
				t.Fatalf("exporter %s with status %q, want the replacement still %q", replacement.UID, replacement.Status.ExporterStatusValue, jumpstarterdevv1alpha1.ExporterStatusOffline)
			}
		})
	})
}

// exporterOnline runs the exporter reconciler, over the streams svc counts, on
// test-exporter and reports whether it left the exporter online.
func exporterOnline(t *testing.T, svc *ControllerService, store client.Client) func() bool {
	t.Helper()
	if err := corev1.AddToScheme(store.Scheme()); err != nil {
		t.Fatal(err)
	}
	signer, err := oidc.NewSignerFromSeed([]byte("liveness"), "https://example.com", "dummy")
	if err != nil {
		t.Fatal(err)
	}
	reconciler := &controller.ExporterReconciler{
		Client: store, Scheme: store.Scheme(), Signer: signer, Connections: svc.Connections,
	}
	key := client.ObjectKey{Namespace: "default", Name: "test-exporter"}
	return func() bool {
		t.Helper()
		if _, err := reconciler.Reconcile(context.Background(), reconcile.Request{NamespacedName: key}); err != nil {
			t.Fatal(err)
		}
		var exporter jumpstarterdevv1alpha1.Exporter
		if err := store.Get(context.Background(), key, &exporter); err != nil {
			t.Fatal(err)
		}
		return meta.IsStatusConditionTrue(exporter.Status.Conditions, string(jumpstarterdevv1alpha1.ExporterConditionTypeOnline))
	}
}

// laggingCache is a ControllerService whose cache can disagree with its API
// server, as a cache that is behind does. The API server holds test-exporter
// with UID "incarnation", assigned lease a: the incarnation that
// authenticates the stream. It also holds lease b, which is assigned to the
// predecessor that predecessorExporter returns. The cache starts out with the
// objects given.
type laggingCache struct {
	svc      *ControllerService
	api      client.Client
	cache    client.Client
	informer *controllertest.FakeInformer
	// One per read of the exporter from the API server, authentication's
	// included.
	apiReads  chan struct{}
	readCount atomic.Int32
	failRead  func(n int32) error
}

func newLaggingCache(t *testing.T, cached ...client.Object) *laggingCache {
	t.Helper()
	svc, api := leaseHooksService(t, jumpstarterdevv1alpha1.ExporterStatus{})
	incarnation := &jumpstarterdevv1alpha1.Exporter{}
	key := client.ObjectKey{Namespace: "default", Name: "test-exporter"}
	if err := api.Get(context.Background(), key, incarnation); err != nil {
		t.Fatal(err)
	}
	if err := api.Delete(context.Background(), incarnation); err != nil {
		t.Fatal(err)
	}
	incarnation.UID = "incarnation"
	incarnation.ResourceVersion = ""
	if err := api.Create(context.Background(), incarnation); err != nil {
		t.Fatal(err)
	}
	if err := api.Status().Patch(context.Background(), incarnation, client.RawPatch(types.MergePatchType,
		[]byte(`{"status":{"leaseHooks":{"leaseRef":{"name":"a"},"leaseUID":"a-uid"}}}`))); err != nil {
		t.Fatal(err)
	}
	l := &laggingCache{
		api: api,
		cache: fake.NewClientBuilder().WithScheme(api.Scheme()).WithObjects(cached...).
			WithIndex(&jumpstarterdevv1alpha1.Lease{}, leaseAssignedExporterField, leaseAssignedExporter).Build(),
		apiReads: make(chan struct{}, 1000),
		svc:      svc,
	}
	svc.Client = interceptor.NewClient(api, interceptor.Funcs{
		Get: func(ctx context.Context, c client.WithWatch, key client.ObjectKey, obj client.Object, opts ...client.GetOption) error {
			if _, ok := obj.(*jumpstarterdevv1alpha1.Exporter); ok {
				n := l.readCount.Add(1)
				select {
				case l.apiReads <- struct{}{}:
				default:
				}
				if l.failRead != nil {
					if err := l.failRead(n); err != nil {
						return err
					}
				}
			}
			return c.Get(ctx, key, obj, opts...)
		},
	})
	l.informer = streamExporters(t, svc, l.cache)
	return l
}

// incarnation returns the exporter that authenticated, as the API server holds it.
func (l *laggingCache) incarnation(t *testing.T) *jumpstarterdevv1alpha1.Exporter {
	t.Helper()
	var exporter jumpstarterdevv1alpha1.Exporter
	if err := l.api.Get(context.Background(), client.ObjectKey{Namespace: "default", Name: "test-exporter"}, &exporter); err != nil {
		t.Fatal(err)
	}
	return &exporter
}

// await receives from c, failing if the stream sends or ends first.
func await(t *testing.T, c <-chan struct{}, what string, stream *capturingStatusStream, done <-chan error) {
	t.Helper()
	select {
	case <-c:
	case resp := <-stream.sent:
		t.Fatalf("sent %v before %s", resp, what)
	case err := <-done:
		t.Fatalf("Status ended with %v before %s", err, what)
	case <-time.After(5 * time.Second):
		t.Fatalf("timed out waiting for %s", what)
	}
}

// awaitWaiting returns once the stream has found no news of its incarnation in
// the cache and asked the API server about it, after authentication did. It
// fails if the stream sends anything or ends before.
func (l *laggingCache) awaitWaiting(t *testing.T, stream *capturingStatusStream, done <-chan error) {
	t.Helper()
	await(t, l.apiReads, "authentication's read of the exporter", stream, done)
	await(t, l.apiReads, "the stream's read of the exporter from the API server", stream, done)
}

// predecessorExporter is an exporter deleted before test-exporter's
// incarnation was created under its name.
func predecessorExporter() *jumpstarterdevv1alpha1.Exporter {
	return &jumpstarterdevv1alpha1.Exporter{
		ObjectMeta: metav1.ObjectMeta{Name: "test-exporter", Namespace: "default", UID: "predecessor"},
		Status: jumpstarterdevv1alpha1.ExporterStatus{LeaseHooks: &jumpstarterdevv1alpha1.ExporterLeaseHooks{
			LeaseRef: corev1.LocalObjectReference{Name: "b"}, LeaseUID: "b-uid",
		}},
	}
}

// Authentication reads the exporter from the API server, and the stream reads
// it from the cache, which can be behind: an exporter created a moment ago may
// be missing from it, and one recreated a moment ago may still be cached as
// its predecessor. The stream waits for the cache to catch up, sending nothing
// in the meantime, and in particular not the predecessor's state, then serves
// the incarnation without ending.
func TestStatusStreamWaitsForTheCacheToHoldItsExporter(t *testing.T) {
	predecessor := predecessorExporter()
	cases := map[string]struct {
		cached  []client.Object
		catchUp func(*laggingCache, *jumpstarterdevv1alpha1.Exporter) error
	}{
		"not cached yet": {
			catchUp: func(l *laggingCache, incarnation *jumpstarterdevv1alpha1.Exporter) error {
				if err := l.cache.Create(context.Background(), incarnation); err != nil {
					return err
				}
				l.informer.Add(incarnation)
				return nil
			},
		},
		"predecessor cached": {
			cached: []client.Object{predecessor},
			catchUp: func(l *laggingCache, incarnation *jumpstarterdevv1alpha1.Exporter) error {
				if err := l.cache.Delete(context.Background(), predecessor); err != nil {
					return err
				}
				if err := l.cache.Create(context.Background(), incarnation); err != nil {
					return err
				}
				l.informer.Update(predecessor, incarnation)
				return nil
			},
		},
	}
	for name, tc := range cases {
		t.Run(name, func(t *testing.T) {
			var cached []client.Object
			for _, obj := range tc.cached {
				cached = append(cached, obj.DeepCopyObject().(client.Object))
			}
			l := newLaggingCache(t, cached...)
			ctx, cancel := context.WithCancel(exporterRPCContext(context.Background()))
			defer cancel()
			stream := &capturingStatusStream{ctx: ctx, sent: make(chan *pb.StatusResponse, 2)}
			done := startStatus(l.svc, stream)
			l.awaitWaiting(t, stream, done)

			incarnation := l.incarnation(t)
			incarnation.ResourceVersion = ""
			if err := tc.catchUp(l, incarnation); err != nil {
				t.Fatal(err)
			}
			select {
			case resp := <-stream.sent:
				if resp.GetLeaseHooks().GetLeaseName() != "a" {
					t.Fatalf("first snapshot %v, want the incarnation's record of lease a", resp)
				}
			case err := <-done:
				t.Fatalf("Status ended with %v while the cache was catching up", err)
			case <-time.After(5 * time.Second):
				t.Fatal("timed out waiting for a StatusResponse")
			}
			cancel()
			if err := waitStatusEnd(t, done); err != nil {
				t.Fatalf("Status: %v", err)
			}
		})
	}
}

// No event may ever reach a waiting stream: an informer that relists after a
// gap skips an incarnation created and deleted in between. So a waiting
// stream asks the API server again every statusRecheckInterval, ending once
// the incarnation is gone, and only then: a cache that stays behind costs one
// read per interval, not a busy loop. Both run on synctest's fake clock.
func TestWaitingStatusStreamRechecksTheAPIServer(t *testing.T) {
	t.Run("gone", func(t *testing.T) {
		synctest.Test(t, func(t *testing.T) {
			l := newLaggingCache(t)
			ctx, cancel := context.WithCancel(exporterRPCContext(context.Background()))
			defer cancel()
			stream := &capturingStatusStream{ctx: ctx, sent: make(chan *pb.StatusResponse, 1)}
			done := startStatus(l.svc, stream)
			l.awaitWaiting(t, stream, done)

			if err := l.api.Delete(context.Background(), l.incarnation(t)); err != nil {
				t.Fatal(err)
			}
			time.Sleep(statusRecheckInterval)
			synctest.Wait()
			select {
			case resp := <-stream.sent:
				t.Fatalf("sent %v while waiting", resp)
			case err := <-done:
				if status.Code(err) != codes.Unavailable {
					t.Fatalf("Status ended with %v, want Unavailable", err)
				}
			default:
				t.Fatal("Status did not end at the recheck")
			}
		})
	})
	t.Run("still there", func(t *testing.T) {
		synctest.Test(t, func(t *testing.T) {
			l := newLaggingCache(t)
			ctx, cancel := context.WithCancel(exporterRPCContext(context.Background()))
			defer cancel()
			stream := &capturingStatusStream{ctx: ctx, sent: make(chan *pb.StatusResponse, 1)}
			done := startStatus(l.svc, stream)
			l.awaitWaiting(t, stream, done)

			const rechecks = 5
			time.Sleep(rechecks*statusRecheckInterval + statusRecheckInterval/2)
			synctest.Wait()
			// Authentication and the first wake-up read once each, then each
			// recheck at most once.
			if reads := l.readCount.Load(); reads > 2+rechecks {
				t.Fatalf("%d reads of the exporter from the API server over %d rechecks", reads, rechecks)
			}
			select {
			case resp := <-stream.sent:
				t.Fatalf("sent %v while waiting", resp)
			case err := <-done:
				t.Fatalf("Status ended with %v while the exporter exists", err)
			default:
			}
			cancel()
			if err := waitStatusEnd(t, done); err != nil {
				t.Fatalf("Status: %v", err)
			}
		})
	})
}

// A failed read from the API server leaves the stream without a verdict on
// its exporter. It ends, as it does when it cannot read the lease, and the
// exporter's reconnect tries again.
func TestStatusStreamEndsWhenItCannotAskTheAPIServer(t *testing.T) {
	l := newLaggingCache(t)
	unavailable := errors.New("api server unavailable")
	l.failRead = func(n int32) error {
		if n > 1 { // authentication's read succeeds
			return unavailable
		}
		return nil
	}
	ctx, cancel := context.WithCancel(exporterRPCContext(context.Background()))
	defer cancel()
	stream := &capturingStatusStream{ctx: ctx, sent: make(chan *pb.StatusResponse, 1)}
	done := startStatus(l.svc, stream)
	if err := waitStatusEnd(t, done); !errors.Is(err, unavailable) {
		t.Fatalf("Status ended with %v, want %v", err, unavailable)
	}
}

// The lease, not the exporter's status.leaseRef, says which lease an exporter
// serves, and every change to it reaches the exporter's streams through the
// Lease informer. No Exporter event fires here: the exporter reconciler copies
// an assignment into leaseRef only later, and a change such as a transfer to
// another client leaves the exporter untouched.
func TestStatusStreamFollowsItsLease(t *testing.T) {
	assign := func(l *jumpstarterdevv1alpha1.Lease) {
		l.Status.ExporterRef = &corev1.LocalObjectReference{Name: "test-exporter"}
	}
	cases := map[string]struct {
		unassigned bool // the lease starts out waiting for an exporter
		change     func(*ControllerService, client.Client, *controllertest.FakeInformer, *jumpstarterdevv1alpha1.Lease) error
		want       func(*pb.StatusResponse) bool
	}{
		"assigned": {
			unassigned: true,
			change: func(_ *ControllerService, store client.Client, informer *controllertest.FakeInformer, _ *jumpstarterdevv1alpha1.Lease) error {
				return updateLease(store, informer, assign)
			},
			want: func(r *pb.StatusResponse) bool { return r.GetLeased() && r.GetLeaseName() == "a" },
		},
		"transferred to another client": {
			change: func(_ *ControllerService, store client.Client, informer *controllertest.FakeInformer, _ *jumpstarterdevv1alpha1.Lease) error {
				return updateLease(store, informer, func(l *jumpstarterdevv1alpha1.Lease) { l.Spec.ClientRef.Name = "second-client" })
			},
			want: func(r *pb.StatusResponse) bool { return r.GetClientName() == "second-client" },
		},
		"ended": {
			change: func(_ *ControllerService, store client.Client, informer *controllertest.FakeInformer, _ *jumpstarterdevv1alpha1.Lease) error {
				return updateLease(store, informer, func(l *jumpstarterdevv1alpha1.Lease) { l.Status.Ended = true })
			},
			want: func(r *pb.StatusResponse) bool { return !r.GetLeased() },
		},
		"deleted": {
			change: func(_ *ControllerService, store client.Client, informer *controllertest.FakeInformer, lease *jumpstarterdevv1alpha1.Lease) error {
				if err := store.Delete(context.Background(), lease); err != nil {
					return err
				}
				informer.Delete(lease)
				return nil
			},
			want: func(r *pb.StatusResponse) bool { return !r.GetLeased() },
		},
		// The fake informer delivers only objects, so the test hands the
		// tombstone of a deletion the watch missed to the handler itself.
		"deleted while unwatched": {
			change: func(svc *ControllerService, store client.Client, _ *controllertest.FakeInformer, lease *jumpstarterdevv1alpha1.Lease) error {
				if err := store.Delete(context.Background(), lease); err != nil {
					return err
				}
				svc.exporterStreams.handler(eventLeaseExporter).OnDelete(
					toolscache.DeletedFinalStateUnknown{Key: "default/a", Obj: lease})
				return nil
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
			streamExporters(t, svc, store)
			informer := leaseInformer(t, svc)
			ctx, cancel := context.WithCancel(exporterRPCContext(context.Background()))
			defer cancel()
			stream := &capturingStatusStream{ctx: ctx, sent: make(chan *pb.StatusResponse, 2)}
			done := startStatus(svc, stream)
			if first := nextStatus(t, stream.sent); first.GetLeased() == tc.unassigned {
				t.Fatalf("first snapshot %v, want leased = %v", first, !tc.unassigned)
			}

			if err := tc.change(svc, store, informer, lease); err != nil {
				t.Fatal(err)
			}
			if resp := nextStatus(t, stream.sent); !tc.want(resp) {
				t.Fatalf("snapshot after the lease changed: %v", resp)
			}
			cancel()
			if err := waitStatusEnd(t, done); err != nil {
				t.Fatalf("Status: %v", err)
			}
		})
	}
}

// The tests above fire a fake informer's events themselves, after changing
// its store as a real informer would. This one runs Status on a real informer
// cache, which shows what they assume of one: an update is in the cache by the
// time the handler hears of it, a deletion reaches the handler, and the lease
// index finds an exporter's lease in its namespace.
var _ = Describe("Status stream on an informer cache", func() {
	It("sends the exporter's updates and ends once it is deleted", func() {
		informers, err := cache.New(cfg, cache.Options{
			Scheme:            scheme.Scheme,
			DefaultNamespaces: map[string]cache.Config{"default": {}},
		})
		Expect(err).NotTo(HaveOccurred())
		Expect(informers.IndexField(ctx, &jumpstarterdevv1alpha1.Lease{},
			leaseAssignedExporterField, leaseAssignedExporter)).To(Succeed())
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
			Client:      k8sClient,
			Cache:       informers,
			Authn:       &passingAuthenticator{userName: "test-user"},
			Authz:       passingAuthorizer{},
			Attr:        &exporterAttributesGetter{namespace: "default", name: exporter.Name},
			Connections: controller.NewExporterConnections(),
		}
		Expect(svc.watchStatusSources(cacheCtx)).To(Succeed())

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
		leaseName := func(r *pb.StatusResponse) string { return r.GetLeaseName() }
		Eventually(stream.sent).WithTimeout(10 * time.Second).
			Should(Receive(WithTransform(leaseName, Equal("informer-lease"))))

		lease.Status.Ended = true
		Expect(k8sClient.Status().Update(ctx, lease)).To(Succeed())
		Eventually(stream.sent).WithTimeout(10 * time.Second).
			Should(Receive(WithTransform((*pb.StatusResponse).GetLeased, BeFalse())))

		Expect(k8sClient.Delete(ctx, exporter)).To(Succeed())
		Eventually(done).WithTimeout(10 * time.Second).
			Should(Receive(WithTransform(status.Code, Equal(codes.Unavailable))))
	})
})
