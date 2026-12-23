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
	"sync"

	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/utils/ptr"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/handler"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"

	jumpstarterdevv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/v1alpha1"
)

// ExporterStreams are the Status streams exporters hold open to this
// controller. A stream is woken when its exporter or that exporter's lease
// changes.
type ExporterStreams struct {
	mu      sync.Mutex
	streams map[*exporterStream]struct{}
}

type exporterStream struct {
	exporter types.NamespacedName
	wake     chan struct{}
}

func NewExporterStreams() *ExporterStreams {
	return &ExporterStreams{streams: map[*exporterStream]struct{}{}}
}

// Open adds a stream of the exporter until close is called. The stream reads
// the exporter each time wake receives, which it does once right away.
func (s *ExporterStreams) Open(exporter *jumpstarterdevv1alpha1.Exporter) (wake <-chan struct{}, close func()) {
	stream := &exporterStream{exporter: client.ObjectKeyFromObject(exporter), wake: make(chan struct{}, 1)}
	stream.wake <- struct{}{}
	s.mu.Lock()
	defer s.mu.Unlock()
	s.streams[stream] = struct{}{}
	return stream.wake, func() {
		s.mu.Lock()
		defer s.mu.Unlock()
		delete(s.streams, stream)
	}
}

// Wake wakes the streams of the named exporter. It never blocks: a stream that
// has yet to act on its last wake-up will read the newer state then.
func (s *ExporterStreams) Wake(exporter types.NamespacedName) {
	s.mu.Lock()
	defer s.mu.Unlock()
	for stream := range s.streams {
		if stream.exporter != exporter {
			continue
		}
		select {
		case stream.wake <- struct{}{}:
		default:
		}
	}
}

// wakeOn wakes the streams of the exporter that exporterOf names on every event
// of an object, and enqueues nothing.
func (s *ExporterStreams) wakeOn(exporterOf func(client.Object) types.NamespacedName) handler.EventHandler {
	return handler.EnqueueRequestsFromMapFunc(func(_ context.Context, object client.Object) []reconcile.Request {
		s.Wake(exporterOf(object))
		return nil
	})
}

// leaseExporter names the exporter a lease was assigned to, also once the lease
// has ended. For an unassigned lease that is no exporter's name.
func leaseExporter(object client.Object) types.NamespacedName {
	lease := object.(*jumpstarterdevv1alpha1.Lease)
	return types.NamespacedName{
		Namespace: lease.Namespace,
		Name:      ptr.Deref(lease.Status.ExporterRef, corev1.LocalObjectReference{}).Name,
	}
}
