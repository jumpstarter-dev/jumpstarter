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
	"time"

	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/util/workqueue"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"
	"sigs.k8s.io/controller-runtime/pkg/source"

	jumpstarterdevv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/v1alpha1"
)

// ExporterConnections counts the Status streams each exporter holds open to
// this controller. An open stream is what keeps an exporter online: the
// exporter reconciler marks it offline once it has held none, and reported
// no status, for exporterOfflineThreshold.
//
// The count lives in memory because only the leader serves Status streams and
// runs the exporter reconciler. A new leader knows nothing of the streams its
// predecessor held, so an exporter it has not seen counts as disconnected
// since this controller began serving: it gets as long to reconnect after a
// failover as after a dropped stream.
//
// Opening a stream, and closing an exporter's last one, hand the exporter to
// the exporter reconciler through source, so it never polls a connected
// exporter.
type ExporterConnections struct {
	mu sync.Mutex
	// serving returns when this controller began serving: the registry's
	// first use, since only the leader uses it.
	serving func() time.Time
	// enqueue hands an exporter to the exporter reconciler. Until its
	// controller starts, and lists every exporter, there is nothing to hand
	// it to.
	enqueue func(types.NamespacedName)
	// An exporter is in open while it holds a stream, in closed once its
	// last stream has ended, and in neither before this controller sees it.
	open   map[incarnation]int
	closed map[incarnation]time.Time
}

// incarnation is one Exporter object. A stream counts only for the object it
// authenticated as, not for another created later under the same name.
type incarnation struct {
	key types.NamespacedName
	uid types.UID
}

func NewExporterConnections() *ExporterConnections {
	return &ExporterConnections{
		serving: sync.OnceValue(time.Now),
		enqueue: func(types.NamespacedName) {},
		open:    map[incarnation]int{},
		closed:  map[incarnation]time.Time{},
	}
}

// Open counts a Status stream of the exporter object until close is called.
func (c *ExporterConnections) Open(key types.NamespacedName, uid types.UID) (close func()) {
	exporter := incarnation{key: key, uid: uid}
	c.mu.Lock()
	defer c.mu.Unlock()
	c.serving()
	delete(c.closed, exporter)
	c.open[exporter]++
	c.enqueue(key)
	return func() {
		c.mu.Lock()
		defer c.mu.Unlock()
		c.open[exporter]--
		if c.open[exporter] > 0 {
			return
		}
		delete(c.open, exporter)
		now := time.Now()
		// Past the threshold, an entry gives the same answer as none, since
		// serving is no later. Sweeping those keeps exporters that are gone,
		// such as the ones ExporterSets replace under new names, from piling up.
		for name, since := range c.closed {
			if now.Sub(since) > exporterOfflineThreshold {
				delete(c.closed, name)
			}
		}
		c.closed[exporter] = now
		c.enqueue(key)
	}
}

// source feeds the exporter reconciler the exporters whose streams changed.
func (c *ExporterConnections) source() source.Source {
	return source.Func(func(_ context.Context, queue workqueue.TypedRateLimitingInterface[reconcile.Request]) error {
		c.mu.Lock()
		defer c.mu.Unlock()
		c.enqueue = func(key types.NamespacedName) { queue.Add(reconcile.Request{NamespacedName: key}) }
		return nil
	})
}

// disconnectedSince returns when the exporter's last Status stream closed, or
// when this controller began serving if it has seen none. disconnected is
// false while the exporter holds a stream open.
func (c *ExporterConnections) disconnectedSince(
	object *jumpstarterdevv1alpha1.Exporter,
) (since time.Time, disconnected bool) {
	exporter := incarnation{key: types.NamespacedName{Namespace: object.Namespace, Name: object.Name}, uid: object.UID}
	c.mu.Lock()
	defer c.mu.Unlock()
	serving := c.serving()
	if c.open[exporter] > 0 {
		return time.Time{}, false
	}
	since, seen := c.closed[exporter]
	if !seen {
		return serving, true
	}
	return since, true
}
