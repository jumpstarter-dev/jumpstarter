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
	"sync"

	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/types"
	toolscache "k8s.io/client-go/tools/cache"
	"sigs.k8s.io/controller-runtime/pkg/client"

	jumpstarterdevv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/v1alpha1"
)

// exporterStreams wakes the Status streams of an exporter when the shared
// informers report a change to it or to a lease assigned to it. A stream holds
// at most one pending wake-up, never a queue of events: when it wakes it reads
// the exporter and its lease from the cache, so a slow stream cannot hold up
// the informers, and it skips the states it was too slow to see.
type exporterStreams struct {
	mu      sync.Mutex
	streams map[toolscache.ObjectName]map[chan struct{}]struct{}
}

func newExporterStreams() *exporterStreams {
	return &exporterStreams{streams: map[toolscache.ObjectName]map[chan struct{}]struct{}{}}
}

// subscribe registers a stream for the named exporter until the returned
// function is called. The channel starts with a wake-up pending, for the
// stream's first snapshot. Since the stream registers before it reads the
// exporter, an update landing between the two wakes it again rather than
// being lost.
func (e *exporterStreams) subscribe(name toolscache.ObjectName) (<-chan struct{}, func()) {
	wake := make(chan struct{}, 1)
	wake <- struct{}{}
	e.mu.Lock()
	defer e.mu.Unlock()
	if e.streams[name] == nil {
		e.streams[name] = map[chan struct{}]struct{}{}
	}
	e.streams[name][wake] = struct{}{}
	return wake, func() {
		e.mu.Lock()
		defer e.mu.Unlock()
		delete(e.streams[name], wake)
		if len(e.streams[name]) == 0 {
			delete(e.streams, name)
		}
	}
}

// wake wakes every stream of the named exporter. It never blocks: a stream
// that already has a wake-up pending reads the newer state anyway.
func (e *exporterStreams) wake(name toolscache.ObjectName) {
	e.mu.Lock()
	defer e.mu.Unlock()
	for wake := range e.streams[name] {
		select {
		case wake <- struct{}{}:
		default:
		}
	}
}

// handler wakes, on every event of one informer, the streams of the exporter
// that exporterOf finds in the event's object.
func (e *exporterStreams) handler(exporterOf func(obj any) *toolscache.ObjectName) toolscache.ResourceEventHandlerFuncs {
	wake := func(obj any) {
		if name := exporterOf(obj); name != nil {
			e.wake(*name)
		}
	}
	return toolscache.ResourceEventHandlerFuncs{
		AddFunc:    wake,
		UpdateFunc: func(_, obj any) { wake(obj) },
		DeleteFunc: wake,
	}
}

// eventExporter names the exporter of an Exporter event. The Exporter informer
// delivers only Exporters and their tombstones, which always have a name.
func eventExporter(obj any) *toolscache.ObjectName {
	name, _ := toolscache.DeletionHandlingObjectToName(obj)
	return &name
}

// eventLeaseExporter names the exporter a Lease event's lease is assigned to,
// or nil while it is assigned to none. The lease controller sets
// status.exporterRef once and never changes it, so the new state of an update
// names the only exporter concerned. The Lease informer delivers only Leases
// and their tombstones.
func eventLeaseExporter(obj any) *toolscache.ObjectName {
	if tombstone, ok := obj.(toolscache.DeletedFinalStateUnknown); ok {
		obj = tombstone.Obj
	}
	lease := obj.(*jumpstarterdevv1alpha1.Lease)
	if lease.Status.ExporterRef == nil {
		return nil
	}
	return &toolscache.ObjectName{Namespace: lease.Namespace, Name: lease.Status.ExporterRef.Name}
}

// watchStatusSources registers the event handlers that wake the Status
// streams on the manager's shared Exporter and Lease informers, instead of
// each stream opening watches of its own. A change to a lease reaches the
// streams of its exporter directly, without waiting for the exporter
// reconciler to copy the assignment into the exporter's status.leaseRef.
func (s *ControllerService) watchStatusSources(ctx context.Context) error {
	streams := newExporterStreams()
	for _, source := range []struct {
		obj        client.Object
		exporterOf func(any) *toolscache.ObjectName
	}{
		{&jumpstarterdevv1alpha1.Exporter{}, eventExporter},
		{&jumpstarterdevv1alpha1.Lease{}, eventLeaseExporter},
	} {
		informer, err := s.Cache.GetInformer(ctx, source.obj)
		if err != nil {
			return err
		}
		if _, err := informer.AddEventHandler(streams.handler(source.exporterOf)); err != nil {
			return err
		}
	}
	s.exporterStreams = streams
	return nil
}

// leaseAssignedExporterField indexes the leases in the manager's cache by the
// exporter they are assigned to. Ended leases are left out, so an exporter's
// entry holds the one lease it serves, if any, however many leases it served
// before.
const leaseAssignedExporterField = "status.assignedExporter"

func leaseAssignedExporter(obj client.Object) []string {
	if exporter := obj.(*jumpstarterdevv1alpha1.Lease).AssignedExporter(); exporter != nil {
		return []string{exporter.Name}
	}
	return nil
}

// incarnation is one exporter object, by name and UID. Once it is deleted, a
// new exporter can be created under its name, with another UID.
type incarnation struct {
	key client.ObjectKey
	uid types.UID
}

// streamPhase is what a Status stream knows of the incarnation it serves. The
// informer cache supplies the incarnation's state, and the API server judges
// whether it exists. The cache cannot judge that: holding nothing under the
// name, or another exporter, is also how it looks while it is behind the API
// server that authenticated the stream.
type streamPhase int

const (
	// streamWaiting: the cache has no news of the incarnation, which the API
	// server holds. The stream sends nothing until the informer catches up.
	streamWaiting streamPhase = iota
	// streamServing: the cache holds the incarnation, whose state the stream
	// sends.
	streamServing
	// streamGone: the API server holds no exporter under the name, or
	// another one. The incarnation was deleted or replaced, and the stream ends.
	streamGone
)

// observe returns the phase a Status stream is in, with the cached
// incarnation while it is serving. Only when the cache has no news of the
// incarnation does observe read the API server. A failed read ends the stream,
// as a failed lease read does, and the exporter's reconnect tries again.
func (s *ControllerService) observe(
	ctx context.Context,
	served incarnation,
) (streamPhase, *jumpstarterdevv1alpha1.Exporter, error) {
	var cached jumpstarterdevv1alpha1.Exporter
	switch err := s.Cache.Get(ctx, served.key, &cached); {
	case err == nil && cached.UID == served.uid:
		return streamServing, &cached, nil
	case err != nil && !apierrors.IsNotFound(err):
		return streamWaiting, nil, err
	}
	var live jumpstarterdevv1alpha1.Exporter
	switch err := s.Client.Get(ctx, served.key, &live); {
	case apierrors.IsNotFound(err), err == nil && live.UID != served.uid:
		return streamGone, nil, nil
	case err != nil:
		return streamWaiting, nil, err
	}
	return streamWaiting, nil, nil
}
