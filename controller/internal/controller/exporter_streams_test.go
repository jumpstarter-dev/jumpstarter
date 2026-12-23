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
	"k8s.io/client-go/tools/events"
	"k8s.io/client-go/util/workqueue"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"

	jumpstarterdevv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/v1alpha1"
	"github.com/jumpstarter-dev/jumpstarter/controller/internal/oidc"
)

// onlineFixture runs the exporter reconciler on one exporter as its controller
// does, on synctest's fake clock: as it starts, when the exporter's status or
// streams change, and when a reconcile asks to look again.
type onlineFixture struct {
	t        *testing.T
	client   client.Client
	streams  *ExporterStreams
	recorder *events.FakeRecorder
	queue    workqueue.TypedRateLimitingInterface[reconcile.Request]
	key      client.ObjectKey
}

func startOnlineFixture(t *testing.T, status jumpstarterdevv1alpha1.ExporterStatus) *onlineFixture {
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
	signer, err := oidc.NewSignerFromSeed([]byte("online"), "https://example.com", "dummy")
	if err != nil {
		t.Fatal(err)
	}
	f := &onlineFixture{
		t:        t,
		client:   fake.NewClientBuilder().WithScheme(scheme).WithStatusSubresource(exporter).WithObjects(exporter).Build(),
		streams:  NewExporterStreams(),
		recorder: events.NewFakeRecorder(100),
		queue:    workqueue.NewTypedRateLimitingQueue(workqueue.DefaultTypedControllerRateLimiter[reconcile.Request]()),
		key:      client.ObjectKeyFromObject(exporter),
	}
	t.Cleanup(f.queue.ShutDown)
	reconciler := &ExporterReconciler{
		Client: f.client, Scheme: scheme, Signer: signer, Recorder: f.recorder, Streams: f.streams,
	}
	if err := f.streams.source().Start(t.Context(), f.queue); err != nil {
		t.Fatal(err)
	}
	f.queue.Add(reconcile.Request{NamespacedName: f.key})
	go func() {
		for {
			request, shutdown := f.queue.Get()
			if shutdown {
				return
			}
			result, err := reconciler.Reconcile(context.Background(), request)
			if err != nil {
				t.Error(err)
			}
			f.queue.AddAfter(request, result.RequeueAfter)
			f.queue.Done(request)
		}
	}()
	return f
}

// report changes the exporter's status as ReportStatus does.
func (f *onlineFixture) report(value, message string) {
	f.t.Helper()
	exporter := f.exporter()
	original := client.MergeFrom(exporter.DeepCopy())
	exporter.Status.ExporterStatusValue, exporter.Status.StatusMessage = value, message
	if err := f.client.Status().Patch(context.Background(), exporter, original); err != nil {
		f.t.Fatal(err)
	}
	f.queue.Add(reconcile.Request{NamespacedName: f.key})
}

func (f *onlineFixture) open() (close func()) {
	_, closeStream := f.streams.Open(f.key, f.exporter().UID)
	return closeStream
}

// exporter returns the exporter once the reconciler has nothing left to do now.
func (f *onlineFixture) exporter() *jumpstarterdevv1alpha1.Exporter {
	f.t.Helper()
	synctest.Wait()
	var exporter jumpstarterdevv1alpha1.Exporter
	if err := f.client.Get(context.Background(), f.key, &exporter); err != nil {
		f.t.Fatal(err)
	}
	return &exporter
}

func (f *onlineFixture) wantOnline(status metav1.ConditionStatus, message string) {
	f.t.Helper()
	online := meta.FindStatusCondition(f.exporter().Status.Conditions, string(jumpstarterdevv1alpha1.ExporterConditionTypeOnline))
	if online == nil || online.Status != status || online.Message != message {
		f.t.Fatalf("Online condition %v, want %s with message %q", online, status, message)
	}
}

func (f *onlineFixture) wantEvents(want ...string) {
	f.t.Helper()
	synctest.Wait()
	var got []string
	for len(f.recorder.Events) > 0 {
		if reason := strings.Fields(<-f.recorder.Events)[1]; reason != "CredentialCreated" {
			got = append(got, reason)
		}
	}
	if !slices.Equal(got, want) {
		f.t.Fatalf("events %v, want %v", got, want)
	}
}

const (
	connected    = "Connected"
	neverSeen    = "Never seen"
	disconnected = "Disconnected for more than 1 minute"
)

// An exporter is online while it holds a Status stream open, and for
// exporterOfflineThreshold after, or after a new leader starts, to reconnect.
func TestExporterOnlineFollowsItsStatusStreams(t *testing.T) {
	// The status an exporter has while online, as an earlier leader left it.
	online := func() jumpstarterdevv1alpha1.ExporterStatus {
		return jumpstarterdevv1alpha1.ExporterStatus{
			LastSeen:            metav1.NewTime(time.Now().Add(-time.Hour)),
			ExporterStatusValue: jumpstarterdevv1alpha1.ExporterStatusAvailable,
			Conditions: []metav1.Condition{{
				Type:   string(jumpstarterdevv1alpha1.ExporterConditionTypeOnline),
				Status: metav1.ConditionTrue, Reason: reasonSeen, Message: connected,
			}},
		}
	}
	cases := map[string]func(t *testing.T){
		"for as long as one is open": func(t *testing.T) {
			f := startOnlineFixture(t, jumpstarterdevv1alpha1.ExporterStatus{})
			f.wantOnline(metav1.ConditionFalse, neverSeen)
			f.open()
			f.wantOnline(metav1.ConditionTrue, connected)
			time.Sleep(time.Hour)
			f.wantOnline(metav1.ConditionTrue, connected)
			f.wantEvents("ExporterOnline")
		},
		"until a minute after the last one closed": func(t *testing.T) {
			f := startOnlineFixture(t, jumpstarterdevv1alpha1.ExporterStatus{})
			closeStream := f.open()
			f.report(jumpstarterdevv1alpha1.ExporterStatusAfterLeaseHookFailed, "cleanup failed")
			closeStream()
			time.Sleep(exporterOfflineThreshold - time.Second)
			f.wantOnline(metav1.ConditionTrue, connected)
			time.Sleep(time.Second)
			f.wantOnline(metav1.ConditionFalse, disconnected)
			f.wantEvents("ExporterOnline", "ExporterOffline")
			if len(f.streams.streams) != 0 {
				t.Fatalf("%d streams left of an exporter that is gone", len(f.streams.streams))
			}
			// What it reported outlives the outage.
			f.open()
			f.wantOnline(metav1.ConditionTrue, connected)
			if got := f.exporter().Status.ExporterStatusValue; got != jumpstarterdevv1alpha1.ExporterStatusAfterLeaseHookFailed {
				t.Fatalf("status %q after an outage, want the one it reported", got)
			}
		},
		"through a reconnect": func(t *testing.T) {
			f := startOnlineFixture(t, jumpstarterdevv1alpha1.ExporterStatus{})
			closeOld := f.open()
			// The new stream can open before the old one is seen to close.
			closeNew := f.open()
			closeOld()
			time.Sleep(2 * exporterOfflineThreshold)
			f.wantOnline(metav1.ConditionTrue, connected)
			closeNew()
			time.Sleep(exporterOfflineThreshold / 2)
			f.open()
			time.Sleep(2 * exporterOfflineThreshold)
			f.wantOnline(metav1.ConditionTrue, connected)
			f.wantEvents("ExporterOnline")
		},
		"through a new leader it reconnects to": func(t *testing.T) {
			f := startOnlineFixture(t, online())
			time.Sleep(exporterOfflineThreshold - time.Second)
			f.wantOnline(metav1.ConditionTrue, connected)
			f.open()
			time.Sleep(2 * exporterOfflineThreshold)
			f.wantOnline(metav1.ConditionTrue, connected)
			f.wantEvents()
		},
		"not after a new leader it does not reconnect to": func(t *testing.T) {
			f := startOnlineFixture(t, online())
			time.Sleep(exporterOfflineThreshold)
			f.wantOnline(metav1.ConditionFalse, disconnected)
			f.wantEvents("ExporterOffline")
		},
		"not because a new leader started": func(t *testing.T) {
			lost := online()
			lost.Conditions[0].Status, lost.Conditions[0].Message = metav1.ConditionFalse, disconnected
			f := startOnlineFixture(t, lost)
			f.wantOnline(metav1.ConditionFalse, disconnected)
			time.Sleep(2 * exporterOfflineThreshold)
			f.wantOnline(metav1.ConditionFalse, disconnected)
			f.wantEvents()
		},
		// A starting exporter reports its status before it opens its stream.
		// ExporterSets replace one that is offline once LastSeen is set.
		"not for a report alone": func(t *testing.T) {
			f := startOnlineFixture(t, jumpstarterdevv1alpha1.ExporterStatus{})
			f.report(jumpstarterdevv1alpha1.ExporterStatusAvailable, "")
			time.Sleep(2 * exporterOfflineThreshold)
			f.wantOnline(metav1.ConditionFalse, neverSeen)
			if exporter := f.exporter(); !exporter.Status.LastSeen.IsZero() {
				t.Fatalf("last seen %v, want never", exporter.Status.LastSeen)
			}
			f.open()
			if exporter := f.exporter(); exporter.Status.LastSeen.IsZero() {
				t.Fatal("never seen, want seen as it came online")
			}
		},
		"not one of an exporter it replaced": func(t *testing.T) {
			f := startOnlineFixture(t, jumpstarterdevv1alpha1.ExporterStatus{})
			f.streams.Open(f.key, "exporter-0")
			f.wantOnline(metav1.ConditionFalse, neverSeen)
		},
		"not once it reported Offline": func(t *testing.T) {
			f := startOnlineFixture(t, online())
			closeStream := f.open()
			f.report(jumpstarterdevv1alpha1.ExporterStatusOffline, "Exporter shutting down")
			f.wantOnline(metav1.ConditionFalse, "Exporter shutting down")
			closeStream()
			time.Sleep(2 * exporterOfflineThreshold)
			f.wantOnline(metav1.ConditionFalse, "Exporter shutting down")
			f.wantEvents("ExporterOffline")
		},
	}
	for name, run := range cases {
		t.Run(name, func(t *testing.T) { synctest.Test(t, run) })
	}
}
