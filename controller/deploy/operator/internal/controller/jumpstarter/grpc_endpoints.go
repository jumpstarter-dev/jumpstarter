/*
Copyright 2026 by the Jumpstarter Authors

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

package jumpstarter

import (
	"context"
	"fmt"
	"regexp"

	routev1 "github.com/openshift/api/route/v1"
	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/client"

	operatorv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/deploy/operator/api/v1alpha1"
	"github.com/jumpstarter-dev/jumpstarter/controller/deploy/operator/internal/controller/jumpstarter/endpoints"
)

// Restrict cleanup to generated names. A router can share a prefix with
// controller resources if the Jumpstarter itself is named "controller-grpc".
var (
	controllerGRPCResource = regexp.MustCompile("^controller-grpc(-[0-9]+)?(-(lb|np|ing|route))?$")
	telemetryGRPCResource  = regexp.MustCompile("^" + telemetryServiceName + "-grpc-[0-9]+(-(lb|np|ing|route))?$")
)

func controllerServiceName(index int) string {
	if index == 0 {
		return "controller-grpc" // Preserve the original Service name.
	}
	return fmt.Sprintf("controller-grpc-%d", index)
}

func recordGRPCResources(wanted map[string]bool, name string, endpoint *operatorv1alpha1.Endpoint) {
	for _, suffix := range endpoints.ServiceSuffixes(endpoint) {
		wanted[name+suffix] = true
	}
	if endpoint.Ingress != nil && endpoint.Ingress.Enabled {
		wanted[name+"-ing"] = true
	}
	if endpoint.Route != nil && endpoint.Route.Enabled {
		wanted[name+"-route"] = true
	}
}

// cleanupGRPCEndpoints removes exposure resources no longer requested by the CR.
// Match names and ownership rather than labels, which endpoint configuration can override.
func (r *JumpstarterReconciler) cleanupGRPCEndpoints(ctx context.Context, js *operatorv1alpha1.Jumpstarter, pattern *regexp.Regexp, wanted map[string]bool) error {
	lists := []client.ObjectList{&corev1.ServiceList{}}
	if r.EndpointReconciler.IngressAvailable {
		lists = append(lists, &networkingv1.IngressList{})
	}
	if r.EndpointReconciler.RouteAvailable {
		lists = append(lists, &routev1.RouteList{})
	}
	for _, list := range lists {
		if err := r.List(ctx, list, client.InNamespace(js.Namespace)); err != nil {
			return err
		}
		items, err := meta.ExtractList(list)
		if err != nil {
			return err
		}
		for _, item := range items {
			obj := item.(client.Object)
			if pattern.MatchString(obj.GetName()) &&
				metav1.IsControlledBy(obj, js) && !wanted[obj.GetName()] {
				uid := obj.GetUID()
				if err := r.Delete(ctx, obj, client.Preconditions{UID: &uid}); client.IgnoreNotFound(err) != nil {
					return err
				}
			}
		}
	}
	return nil
}
