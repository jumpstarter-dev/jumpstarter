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

	toolscache "k8s.io/client-go/tools/cache"

	jumpstarterdevv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/v1alpha1"
)

// exporterStreams wakes the Status streams of an exporter when the shared
// Exporter informer reports a change to it. A stream holds at most one pending
// wake-up, never a queue of events: when it wakes it reads the exporter's
// current state from the cache, so a slow stream cannot hold up the informer,
// and it skips the states it was too slow to see.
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

// wake wakes every stream of the exporter obj names. It never blocks: a stream
// that already has a wake-up pending reads the newer state anyway.
func (e *exporterStreams) wake(obj any) {
	// The Exporter informer delivers only Exporters and their tombstones,
	// which always have a name.
	name, _ := toolscache.DeletionHandlingObjectToName(obj)
	e.mu.Lock()
	defer e.mu.Unlock()
	for wake := range e.streams[name] {
		select {
		case wake <- struct{}{}:
		default:
		}
	}
}

// Every event wakes the exporter's streams, a lastSeen heartbeat included: a
// stream re-reads the lease on each wake-up, which is how lease changes that
// leave the exporter untouched (such as a transfer to another client) reach it.
func (e *exporterStreams) OnAdd(obj any, _ bool) { e.wake(obj) }
func (e *exporterStreams) OnUpdate(_, obj any)   { e.wake(obj) }
func (e *exporterStreams) OnDelete(obj any)      { e.wake(obj) }

// watchExporters registers the one event handler on the manager's shared
// Exporter informer that wakes the Status streams, instead of each stream
// opening a watch of its own.
func (s *ControllerService) watchExporters(ctx context.Context) error {
	informer, err := s.Cache.GetInformer(ctx, &jumpstarterdevv1alpha1.Exporter{})
	if err != nil {
		return err
	}
	streams := newExporterStreams()
	if _, err := informer.AddEventHandler(streams); err != nil {
		return err
	}
	s.exporterStreams = streams
	return nil
}
