/*
Copyright 2025.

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

package v1alpha1

import (
	"maps"

	jumpstarterdevv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/v1alpha1"
	"k8s.io/apimachinery/pkg/labels"
	"k8s.io/apimachinery/pkg/util/validation"
)

const (
	// LabelExporterSetName bridges the grandparent lookup (ExporterSet ->
	// Exporter -> Pod), and tells clients which pool an exporter came from:
	// membership otherwise lives only in ownerReferences, which the client API
	// does not expose.
	LabelExporterSetName = "exporterset.jumpstarter.dev/name"

	// LabelVirtualTargetClass and LabelProvisioner name the VirtualTargetClass
	// backing the pool and the provisioner named by that class. Together they
	// let clients tell how an exporter is provisioned without cluster access:
	// the provisioner is a property of the class, which a client cannot read,
	// so it is carried on the Exporter.
	//
	// All three identity labels are client-visible by default. The operator
	// lists them in hiddenLabels.keys so they stay out of `jmp get exporters`
	// unless --show-hidden-labels is passed; they remain usable in selectors.
	LabelVirtualTargetClass = "exporterset.jumpstarter.dev/class"
	LabelProvisioner        = "exporterset.jumpstarter.dev/provisioner"
)

// IdentityLabels returns the labels that mark an exporter as a member of the
// set, provisioned by provisioner, and the identity keys to remove from it.
//
// A value that is not a valid label value (object names may be up to 253
// characters, label values only 63) can't be set: patching it would fail with
// a 422 on every reconcile. Its key is removed instead, so an exporter never
// keeps a stale value (say, the class it had before the set moved to a
// long-named class).
func (es *ExporterSet) IdentityLabels(provisioner string) (set map[string]string, remove []string) {
	candidates := map[string]string{
		LabelExporterSetName:    es.Name,
		LabelVirtualTargetClass: es.Spec.VirtualTargetClassName,
		LabelProvisioner:        provisioner,
	}
	set = make(map[string]string, len(candidates))
	for key, value := range candidates {
		if value == "" || len(validation.IsValidLabelValue(value)) > 0 {
			remove = append(remove, key)
			continue
		}
		set[key] = value
	}
	return set, remove
}

// MemberLabels returns the labels an exporter of the set carries: the set's
// template labels plus its identity labels. The identity keys are reserved for
// the set: they override template values and are dropped from the template
// when the set omits them, so a template can never misreport pool membership.
func (es *ExporterSet) MemberLabels(provisioner string) map[string]string {
	memberLabels := map[string]string{}
	maps.Copy(memberLabels, es.Spec.Template.Metadata.Labels)
	set, remove := es.IdentityLabels(provisioner)
	for _, key := range remove {
		delete(memberLabels, key)
	}
	maps.Copy(memberLabels, set)
	return memberLabels
}

// ServesLease reports whether a member of the set could serve the lease. The
// lease controller asks it to find the sets a lease that no existing exporter
// can serve could wait on, and the sets ask it to count pending leases that
// name no set as demand, so the two cannot disagree.
//
// A set being deleted will not provision, so it serves nothing. A lease for a
// named exporter is no demand for any set, and neither is one with an empty
// selector, which would match every set. Otherwise the lease's selector must
// match the labels the set gives its members.
func (es *ExporterSet) ServesLease(lease *jumpstarterdevv1alpha1.Lease, provisioner string) bool {
	if !es.DeletionTimestamp.IsZero() || lease.Spec.ExporterRef != nil {
		return false
	}
	selector, err := lease.GetExporterSelector()
	if err != nil || selector.Empty() {
		return false
	}
	return selector.Matches(labels.Set(es.MemberLabels(provisioner)))
}
