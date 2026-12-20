package controller

import (
	"testing"
	"time"

	jumpstarterdevv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/v1alpha1"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/client-go/tools/events"
)

func TestClientEmitEventfNilRecorderDoesNotPanic(t *testing.T) {
	reconciler := &ClientReconciler{}
	client := &jumpstarterdevv1alpha1.Client{}

	assertNotPanics(t, func() {
		reconciler.emitEventf(client, corev1.EventTypeNormal, "CredentialCreated", "CreateCredential", "secret=%s", "test-secret")
	})
}

func TestExporterEmitEventfNilRecorderDoesNotPanic(t *testing.T) {
	reconciler := &ExporterReconciler{}
	exporter := &jumpstarterdevv1alpha1.Exporter{}

	assertNotPanics(t, func() {
		reconciler.emitEventf(exporter, corev1.EventTypeNormal, "ExporterOnline", "UpdateStatus", "exporter=%s", "test-exporter")
	})
}

func TestExporterEmitEventfWritesEvent(t *testing.T) {
	recorder := events.NewFakeRecorder(1)
	reconciler := &ExporterReconciler{Recorder: recorder}
	exporter := &jumpstarterdevv1alpha1.Exporter{}

	reconciler.emitEventf(exporter, corev1.EventTypeNormal, "ExporterOnline", "UpdateStatus", "exporter=%s", "test-exporter")

	select {
	case event := <-recorder.Events:
		if event == "" {
			t.Fatal("expected non-empty event payload")
		}
	case <-time.After(2 * time.Second):
		t.Fatal("expected event to be emitted")
	}
}

func assertNotPanics(t *testing.T, fn func()) {
	t.Helper()
	defer func() {
		if r := recover(); r != nil {
			t.Fatalf("unexpected panic: %v", r)
		}
	}()
	fn()
}
