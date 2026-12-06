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
	"slices"
	"strings"
	"testing"

	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

func exporterSet(class string, templateLabels map[string]string) *ExporterSet {
	return &ExporterSet{
		ObjectMeta: metav1.ObjectMeta{Name: "demo-set", Namespace: "default"},
		Spec: ExporterSetSpec{
			VirtualTargetClassName: class,
			Template:               ExporterSetTemplate{Metadata: EmbeddedObjectMeta{Labels: templateLabels}},
		},
	}
}

func TestMemberLabels_survivesNilTemplateLabels(t *testing.T) {
	labels := exporterSet("qemu-class", nil).MemberLabels("qemu")
	if labels[LabelExporterSetName] != "demo-set" {
		t.Errorf("expected set name label, got %v", labels)
	}
}

func TestMemberLabels_identityWinsOverTemplate(t *testing.T) {
	labels := exporterSet("qemu-class", map[string]string{
		LabelExporterSetName: "spoofed",
		"board":              "rpi4",
	}).MemberLabels("qemu")
	if labels[LabelExporterSetName] != "demo-set" {
		t.Errorf("template must not override pool membership, got %q", labels[LabelExporterSetName])
	}
	if labels["board"] != "rpi4" {
		t.Errorf("unrelated template label lost: %v", labels)
	}
}

func TestIdentityLabels_skipsInvalidLabelValues(t *testing.T) {
	// Object names may be up to 253 characters; label values only 63.
	set, remove := exporterSet(strings.Repeat("c", 64), nil).IdentityLabels("qemu")
	if _, ok := set[LabelVirtualTargetClass]; ok {
		t.Errorf("class label should be omitted for an invalid value, got %v", set)
	}
	if !slices.Contains(remove, LabelVirtualTargetClass) {
		t.Errorf("class label should be marked for removal, got %v", remove)
	}
	if set[LabelExporterSetName] != "demo-set" {
		t.Errorf("valid labels should still be set, got %v", set)
	}
}

func TestMemberLabels_dropsReservedTemplateKeyWhenOmitted(t *testing.T) {
	labels := exporterSet(strings.Repeat("c", 64), map[string]string{
		LabelVirtualTargetClass: "misleading",
		"board":                 "rpi4",
	}).MemberLabels("qemu")
	if v, ok := labels[LabelVirtualTargetClass]; ok {
		t.Errorf("template must not supply an omitted identity label, got %q", v)
	}
	if labels["board"] != "rpi4" {
		t.Errorf("unrelated template label lost: %v", labels)
	}
}
