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

package controller

import (
	"context"
	"slices"
	"strings"
	"testing"
	"testing/synctest"
	"time"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/client-go/tools/record"
	"k8s.io/client-go/util/workqueue"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"

	jumpstarterdevv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/v1alpha1"
	"github.com/jumpstarter-dev/jumpstarter/controller/internal/oidc"
)

// livenessFixture is an exporter for the exporter reconciler to judge, on
// synctest's fake clock, with the reconciler's events.
type livenessFixture struct {
	t          *testing.T
	client     client.Client
	reconciler *ExporterReconciler
	recorder   *record.FakeRecorder
	key        client.ObjectKey
}

func newLivenessFixture(t *testing.T, status jumpstarterdevv1alpha1.ExporterStatus) *livenessFixture {
	t.Helper()
	scheme := runtime.NewScheme()
	if err := corev1.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	if err := jumpstarterdevv1alpha1.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	exporter := &jumpstarterdevv1alpha1.Exporter{
		ObjectMeta: metav1.ObjectMeta{Name: "exporter", Namespace: "lab", UID: "exporter-1"},
		Status:     status,
	}
	c := fake.NewClientBuilder().WithScheme(scheme).WithStatusSubresource(exporter).WithObjects(exporter).Build()
	signer, err := oidc.NewSignerFromSeed([]byte("liveness"), "https://example.com", "dummy")
	if err != nil {
		t.Fatal(err)
	}
	recorder := record.NewFakeRecorder(100)
	return &livenessFixture{
		t:      t,
		client: c,
		reconciler: &ExporterReconciler{
			Client: c, Scheme: scheme, Signer: signer, Recorder: recorder, Connections: NewExporterConnections(),
		},
		recorder: recorder,
		key:      client.ObjectKeyFromObject(exporter),
	}
}

// open opens a Status stream of the exporter until the returned func is
// called.
func (f *livenessFixture) open() (close func()) {
	return f.reconciler.Connections.Open(f.key, "exporter-1")
}

// reconcile returns the exporter the reconciler leaves and when it asked to
// run again.
func (f *livenessFixture) reconcile() (*jumpstarterdevv1alpha1.Exporter, time.Duration) {
	f.t.Helper()
	result, err := f.reconciler.Reconcile(context.Background(), reconcile.Request{NamespacedName: f.key})
	if err != nil {
		f.t.Fatal(err)
	}
	var exporter jumpstarterdevv1alpha1.Exporter
	if err := f.client.Get(context.Background(), f.key, &exporter); err != nil {
		f.t.Fatal(err)
	}
	return &exporter, result.RequeueAfter
}

// events returns the reasons of the events emitted since the last call.
func (f *livenessFixture) events() []string {
	var reasons []string
	for {
		select {
		case event := <-f.recorder.Events:
			reasons = append(reasons, strings.Fields(event)[1])
		default:
			return reasons
		}
	}
}

func isOnline(exporter *jumpstarterdevv1alpha1.Exporter) bool {
	return meta.IsStatusConditionTrue(exporter.Status.Conditions, string(jumpstarterdevv1alpha1.ExporterConditionTypeOnline))
}

// An exporter's Online condition follows its Status streams, not a timestamp:
// it is online while it holds one open, however long it goes without writing
// its status. Once its last stream closes, or when a new leader that has seen
// none of its streams starts, it keeps its condition for
// exporterOfflineThreshold, time to reconnect, and is offline after that.
func TestExporterOnlineFollowsStatusStreams(t *testing.T) {
	// Called in each bubble: synctest's clock starts in 2000.
	lastSeenLongAgo := func() metav1.Time { return metav1.NewTime(time.Now().Add(-time.Hour)) }
	statusOnline := func(value string) jumpstarterdevv1alpha1.ExporterStatus {
		status := jumpstarterdevv1alpha1.ExporterStatus{LastSeen: lastSeenLongAgo(), ExporterStatusValue: value}
		meta.SetStatusCondition(&status.Conditions, metav1.Condition{
			Type: string(jumpstarterdevv1alpha1.ExporterConditionTypeOnline), Status: metav1.ConditionTrue, Reason: reasonSeen,
		})
		return status
	}
	cases := map[string]func(t *testing.T){
		"an open stream keeps it online": func(t *testing.T) {
			f := newLivenessFixture(t, jumpstarterdevv1alpha1.ExporterStatus{LastSeen: lastSeenLongAgo()})
			defer f.open()()
			for range 3 {
				exporter, requeue := f.reconcile()
				if !isOnline(exporter) {
					t.Fatalf("offline with a stream open: %v", exporter.Status.Conditions)
				}
				// Closing the stream hands the exporter to the reconciler, so
				// only the credential asks to look again.
				if requeue != tokenExpiryRequeueInterval {
					t.Fatalf("requeue %v, want only the credential's", requeue)
				}
				time.Sleep(time.Hour)
			}
		},
		"a closed stream is an outage after the threshold": func(t *testing.T) {
			f := newLivenessFixture(t, jumpstarterdevv1alpha1.ExporterStatus{LastSeen: lastSeenLongAgo()})
			closeStream := f.open()
			f.reconcile()
			f.events()
			closeStream()
			time.Sleep(exporterOfflineThreshold - time.Second)
			exporter, requeue := f.reconcile()
			if !isOnline(exporter) || requeue != time.Second {
				t.Fatalf("online %v, requeue %v; want online until the threshold, requeued for it", isOnline(exporter), requeue)
			}
			time.Sleep(requeue)
			exporter, _ = f.reconcile()
			if isOnline(exporter) || exporter.Status.ExporterStatusValue != jumpstarterdevv1alpha1.ExporterStatusOffline {
				t.Fatalf("online %v, status %q; want offline", isOnline(exporter), exporter.Status.ExporterStatusValue)
			}
			if events := f.events(); !slices.Equal(events, []string{"ExporterOffline"}) {
				t.Fatalf("events %v, want ExporterOffline", events)
			}
		},
		"a reconnect within the threshold is no outage": func(t *testing.T) {
			f := newLivenessFixture(t, jumpstarterdevv1alpha1.ExporterStatus{LastSeen: lastSeenLongAgo()})
			closeOld := f.open()
			f.reconcile()
			f.events()
			// The new stream can open before the old one is seen to close.
			closeNew := f.open()
			closeOld()
			time.Sleep(2 * exporterOfflineThreshold)
			if exporter, _ := f.reconcile(); !isOnline(exporter) {
				t.Fatal("offline with the newer stream open")
			}
			closeNew()
			time.Sleep(exporterOfflineThreshold / 2)
			defer f.open()()
			time.Sleep(2 * exporterOfflineThreshold)
			if exporter, _ := f.reconcile(); !isOnline(exporter) {
				t.Fatal("offline after reconnecting within the threshold")
			}
			if events := f.events(); len(events) != 0 {
				t.Fatalf("events %v, want none", events)
			}
		},
		"a new leader gives exporters it has not seen time to reconnect": func(t *testing.T) {
			f := newLivenessFixture(t, statusOnline(jumpstarterdevv1alpha1.ExporterStatusAvailable))
			exporter, requeue := f.reconcile()
			if !isOnline(exporter) || requeue != exporterOfflineThreshold {
				t.Fatalf("online %v, requeue %v; want online, requeued for the threshold", isOnline(exporter), requeue)
			}
			time.Sleep(requeue)
			if exporter, _ := f.reconcile(); isOnline(exporter) {
				t.Fatal("online a threshold after this controller started without a stream")
			}
		},
		"a new leader does not bring an offline exporter online": func(t *testing.T) {
			status := jumpstarterdevv1alpha1.ExporterStatus{
				LastSeen: lastSeenLongAgo(), ExporterStatusValue: jumpstarterdevv1alpha1.ExporterStatusOffline,
			}
			meta.SetStatusCondition(&status.Conditions, metav1.Condition{
				Type: string(jumpstarterdevv1alpha1.ExporterConditionTypeOnline), Status: metav1.ConditionFalse, Reason: reasonSeen,
			})
			f := newLivenessFixture(t, status)
			if exporter, _ := f.reconcile(); isOnline(exporter) {
				t.Fatal("online without a stream")
			}
			if events := f.events(); slices.Contains(events, "ExporterOnline") {
				t.Fatalf("events %v", events)
			}
		},
		"a status report before the stream opens is no outage": func(t *testing.T) {
			// A restarting exporter reports its status, then opens its stream,
			// to a controller that has served for longer than the threshold.
			f := newLivenessFixture(t, jumpstarterdevv1alpha1.ExporterStatus{
				LastSeen: lastSeenLongAgo(), ExporterStatusValue: jumpstarterdevv1alpha1.ExporterStatusOffline,
			})
			f.reconcile()
			time.Sleep(2 * exporterOfflineThreshold)
			f.reconcile()
			f.events()
			reportStatus := statusOnline(jumpstarterdevv1alpha1.ExporterStatusAvailable)
			reportStatus.LastSeen = metav1.Now()
			exporter := &jumpstarterdevv1alpha1.Exporter{}
			if err := f.client.Get(context.Background(), f.key, exporter); err != nil {
				t.Fatal(err)
			}
			exporter.Status = reportStatus
			if err := f.client.Status().Update(context.Background(), exporter); err != nil {
				t.Fatal(err)
			}
			exporter, requeue := f.reconcile()
			if !isOnline(exporter) || exporter.Status.ExporterStatusValue != jumpstarterdevv1alpha1.ExporterStatusAvailable ||
				requeue != exporterOfflineThreshold {
				t.Fatalf("online %v, status %q, requeue %v; want the reported Available, requeued for the threshold",
					isOnline(exporter), exporter.Status.ExporterStatusValue, requeue)
			}
			defer f.open()()
			if exporter, _ := f.reconcile(); !isOnline(exporter) {
				t.Fatal("offline with its stream open")
			}
			if events := f.events(); slices.Contains(events, "ExporterOffline") {
				t.Fatalf("events %v", events)
			}
		},
		"a stream of a deleted exporter does not keep its successor online": func(t *testing.T) {
			f := newLivenessFixture(t, jumpstarterdevv1alpha1.ExporterStatus{})
			// The stream outlives its exporter until it next looks at it.
			defer f.reconciler.Connections.Open(f.key, "exporter-0")()
			if exporter, _ := f.reconcile(); isOnline(exporter) {
				t.Fatal("online through its predecessor's stream")
			}
		},
		"an exporter that reports Offline is offline while still connected": func(t *testing.T) {
			f := newLivenessFixture(t, statusOnline(jumpstarterdevv1alpha1.ExporterStatusOffline))
			defer f.open()()
			exporter, _ := f.reconcile()
			condition := meta.FindStatusCondition(exporter.Status.Conditions, string(jumpstarterdevv1alpha1.ExporterConditionTypeOnline))
			if condition.Status != metav1.ConditionFalse || condition.Reason != "Offline" {
				t.Fatalf("Online condition %v, want False for the reported Offline", condition)
			}
		},
	}
	for name, run := range cases {
		t.Run(name, func(t *testing.T) { synctest.Test(t, run) })
	}
}

// An exporter marked Offline stays offline until it reconnects, which clears
// Offline: the reconciler keeps the reason the exporter gave as it shut down,
// and has nothing to wait for.
func TestExporterMarkedOfflineStaysOffline(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		// As ReportStatus leaves an exporter that reports Offline.
		status := jumpstarterdevv1alpha1.ExporterStatus{
			LastSeen: metav1.Now(), ExporterStatusValue: jumpstarterdevv1alpha1.ExporterStatusOffline,
			StatusMessage: "Exporter shutting down",
		}
		meta.SetStatusCondition(&status.Conditions, metav1.Condition{
			Type: string(jumpstarterdevv1alpha1.ExporterConditionTypeOnline), Status: metav1.ConditionFalse,
			Reason: "Offline", Message: "Exporter shutting down",
		})
		f := newLivenessFixture(t, status)
		f.open()()
		if _, requeue := f.reconcile(); requeue != tokenExpiryRequeueInterval {
			t.Fatalf("requeue %v, want only the credential's", requeue)
		}
		time.Sleep(2 * exporterOfflineThreshold)
		exporter, _ := f.reconcile()
		condition := meta.FindStatusCondition(exporter.Status.Conditions, string(jumpstarterdevv1alpha1.ExporterConditionTypeOnline))
		if condition.Status != metav1.ConditionFalse || condition.Reason != "Offline" ||
			condition.Message != "Exporter shutting down" {
			t.Fatalf("Online condition %v, want the reason the exporter gave", condition)
		}
	})
}

// ExporterSets replace exporters under new names, one per lease, so the
// disconnects of exporters that are gone must not pile up.
func TestExporterConnectionsForgetOldDisconnects(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		c := NewExporterConnections()
		for _, name := range []string{"a", "b", "c"} {
			c.Open(client.ObjectKey{Namespace: "lab", Name: name}, "")()
		}
		time.Sleep(exporterOfflineThreshold + time.Second)
		c.Open(client.ObjectKey{Namespace: "lab", Name: "d"}, "")()
		if len(c.closed) != 1 {
			t.Fatalf("%d disconnects remembered, want only the recent one", len(c.closed))
		}
	})
}

// The exporter reconciler learns of streams from the registry, not by polling:
// opening a stream and closing an exporter's last one enqueue the exporter.
func TestExporterConnectionsEnqueueStreamChanges(t *testing.T) {
	c := NewExporterConnections()
	key := client.ObjectKey{Namespace: "lab", Name: "exporter"}
	// Before the controller starts, which then reconciles every exporter.
	c.Open(key, "exporter-1")()
	queue := workqueue.NewTypedRateLimitingQueue(workqueue.DefaultTypedControllerRateLimiter[reconcile.Request]())
	defer queue.ShutDown()
	if err := c.source().Start(context.Background(), queue); err != nil {
		t.Fatal(err)
	}
	enqueued := func() bool {
		t.Helper()
		if queue.Len() == 0 {
			return false
		}
		request, _ := queue.Get()
		queue.Done(request)
		if request.NamespacedName != key {
			t.Fatalf("enqueued %v, want %v", request, key)
		}
		return true
	}
	if enqueued() {
		t.Fatal("enqueued before the controller started")
	}
	closeFirst := c.Open(key, "exporter-1")
	if !enqueued() {
		t.Fatal("not enqueued when a stream opened")
	}
	closeSecond := c.Open(key, "exporter-1")
	enqueued()
	closeFirst()
	if enqueued() {
		t.Fatal("enqueued when a stream closed while another stays open")
	}
	closeSecond()
	if !enqueued() {
		t.Fatal("not enqueued when the last stream closed")
	}
}
