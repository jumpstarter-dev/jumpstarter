/*
Copyright 2024.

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
	"bytes"
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"fmt"
	"math"
	"os"
	"path/filepath"
	"runtime"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/golang-jwt/jwt/v5"
	jumpstarterdevv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/v1alpha1"
	"github.com/jumpstarter-dev/jumpstarter/controller/internal/config"
	jlog "github.com/jumpstarter-dev/jumpstarter/controller/internal/log"
	"github.com/jumpstarter-dev/jumpstarter/controller/internal/oidc"
	pb "github.com/jumpstarter-dev/jumpstarter/controller/internal/protocol/jumpstarter/v1"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/metadata"
	grpcpeer "google.golang.org/grpc/peer"
	"google.golang.org/grpc/status"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	k8sruntime "k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/apimachinery/pkg/util/validation/field"
	"k8s.io/apiserver/pkg/authentication/authenticator"
	"k8s.io/apiserver/pkg/authentication/user"
	"k8s.io/apiserver/pkg/authorization/authorizer"
	"k8s.io/client-go/tools/record"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"
	logf "sigs.k8s.io/controller-runtime/pkg/log"
	ctrlzap "sigs.k8s.io/controller-runtime/pkg/log/zap"
)

const testRouterToken = "tok"

func drainChannel(ch <-chan *pb.ListenResponse) int {
	count := 0
	for {
		select {
		case <-ch:
			count++
		default:
			return count
		}
	}
}

func TestProtoStatusToString(t *testing.T) {
	tests := []struct {
		name     string
		input    pb.ExporterStatus
		expected string
	}{
		{
			name:     "UNSPECIFIED maps to ExporterStatusUnspecified",
			input:    pb.ExporterStatus_EXPORTER_STATUS_UNSPECIFIED,
			expected: jumpstarterdevv1alpha1.ExporterStatusUnspecified,
		},
		{
			name:     "OFFLINE maps to ExporterStatusOffline",
			input:    pb.ExporterStatus_EXPORTER_STATUS_OFFLINE,
			expected: jumpstarterdevv1alpha1.ExporterStatusOffline,
		},
		{
			name:     "AVAILABLE maps to ExporterStatusAvailable",
			input:    pb.ExporterStatus_EXPORTER_STATUS_AVAILABLE,
			expected: jumpstarterdevv1alpha1.ExporterStatusAvailable,
		},
		{
			name:     "BEFORE_LEASE_HOOK maps to ExporterStatusBeforeLeaseHook",
			input:    pb.ExporterStatus_EXPORTER_STATUS_BEFORE_LEASE_HOOK,
			expected: jumpstarterdevv1alpha1.ExporterStatusBeforeLeaseHook,
		},
		{
			name:     "LEASE_READY maps to ExporterStatusLeaseReady",
			input:    pb.ExporterStatus_EXPORTER_STATUS_LEASE_READY,
			expected: jumpstarterdevv1alpha1.ExporterStatusLeaseReady,
		},
		{
			name:     "AFTER_LEASE_HOOK maps to ExporterStatusAfterLeaseHook",
			input:    pb.ExporterStatus_EXPORTER_STATUS_AFTER_LEASE_HOOK,
			expected: jumpstarterdevv1alpha1.ExporterStatusAfterLeaseHook,
		},
		{
			name:     "BEFORE_LEASE_HOOK_FAILED maps to ExporterStatusBeforeLeaseHookFailed",
			input:    pb.ExporterStatus_EXPORTER_STATUS_BEFORE_LEASE_HOOK_FAILED,
			expected: jumpstarterdevv1alpha1.ExporterStatusBeforeLeaseHookFailed,
		},
		{
			name:     "AFTER_LEASE_HOOK_FAILED maps to ExporterStatusAfterLeaseHookFailed",
			input:    pb.ExporterStatus_EXPORTER_STATUS_AFTER_LEASE_HOOK_FAILED,
			expected: jumpstarterdevv1alpha1.ExporterStatusAfterLeaseHookFailed,
		},
		{
			name:     "Unknown value falls back to ExporterStatusUnspecified",
			input:    pb.ExporterStatus(999),
			expected: jumpstarterdevv1alpha1.ExporterStatusUnspecified,
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			result := protoStatusToString(tt.input)
			if result != tt.expected {
				t.Errorf("protoStatusToString(%v) = %q, want %q", tt.input, result, tt.expected)
			}
		})
	}
}

func TestCheckExporterStatusForDriverCalls(t *testing.T) {
	tests := []struct {
		name           string
		status         string
		expectError    bool
		expectedCode   codes.Code
		expectedSubstr string
	}{
		// Allowed statuses (should return nil)
		{
			name:        "LeaseReady allows driver calls",
			status:      jumpstarterdevv1alpha1.ExporterStatusLeaseReady,
			expectError: false,
		},
		{
			name:        "BeforeLeaseHook allows driver calls (for j commands in hooks)",
			status:      jumpstarterdevv1alpha1.ExporterStatusBeforeLeaseHook,
			expectError: false,
		},
		{
			name:        "AfterLeaseHook allows driver calls (for j commands in hooks)",
			status:      jumpstarterdevv1alpha1.ExporterStatusAfterLeaseHook,
			expectError: false,
		},
		{
			name:        "Unspecified allows driver calls (backwards compatibility)",
			status:      jumpstarterdevv1alpha1.ExporterStatusUnspecified,
			expectError: false,
		},
		{
			name:        "Empty string allows driver calls (backwards compatibility)",
			status:      "",
			expectError: false,
		},
		// Rejected statuses (should return error)
		{
			name:           "Offline is rejected",
			status:         jumpstarterdevv1alpha1.ExporterStatusOffline,
			expectError:    true,
			expectedCode:   codes.FailedPrecondition,
			expectedSubstr: "exporter is offline",
		},
		{
			name:           "Available is rejected",
			status:         jumpstarterdevv1alpha1.ExporterStatusAvailable,
			expectError:    true,
			expectedCode:   codes.FailedPrecondition,
			expectedSubstr: "exporter is not ready",
		},
		{
			name:           "BeforeLeaseHookFailed is rejected",
			status:         jumpstarterdevv1alpha1.ExporterStatusBeforeLeaseHookFailed,
			expectError:    true,
			expectedCode:   codes.FailedPrecondition,
			expectedSubstr: "beforeLease hook failed",
		},
		{
			name:           "AfterLeaseHookFailed is rejected",
			status:         jumpstarterdevv1alpha1.ExporterStatusAfterLeaseHookFailed,
			expectError:    true,
			expectedCode:   codes.FailedPrecondition,
			expectedSubstr: "afterLease hook failed",
		},
		{
			name:           "Unknown status is rejected",
			status:         "SomeUnknownStatus",
			expectError:    true,
			expectedCode:   codes.FailedPrecondition,
			expectedSubstr: "exporter not ready",
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			err := checkExporterStatusForDriverCalls(tt.status)

			if tt.expectError {
				if err == nil {
					t.Errorf("checkExporterStatusForDriverCalls(%q) = nil, want error", tt.status)
					return
				}

				st, ok := status.FromError(err)
				if !ok {
					t.Errorf("expected gRPC status error, got %v", err)
					return
				}

				if st.Code() != tt.expectedCode {
					t.Errorf("error code = %v, want %v", st.Code(), tt.expectedCode)
				}

				if tt.expectedSubstr != "" {
					if !strings.Contains(st.Message(), tt.expectedSubstr) {
						t.Errorf("error message = %q, want to contain %q", st.Message(), tt.expectedSubstr)
					}
				}
			} else {
				if err != nil {
					t.Errorf("checkExporterStatusForDriverCalls(%q) = %v, want nil", tt.status, err)
				}
			}
		})
	}
}

func TestApplyUnregisterStatus(t *testing.T) {
	t.Run("sets offline status with default message", func(t *testing.T) {
		exporter := &jumpstarterdevv1alpha1.Exporter{
			ObjectMeta: metav1.ObjectMeta{
				Name:       "test-exporter",
				Namespace:  "default",
				Generation: 1,
			},
			Status: jumpstarterdevv1alpha1.ExporterStatus{
				ExporterStatusValue: jumpstarterdevv1alpha1.ExporterStatusAvailable,
			},
		}

		applyUnregisterStatus(exporter, "")

		if exporter.Status.ExporterStatusValue != jumpstarterdevv1alpha1.ExporterStatusOffline {
			t.Errorf("ExporterStatusValue = %q, want %q", exporter.Status.ExporterStatusValue, jumpstarterdevv1alpha1.ExporterStatusOffline)
		}
		if exporter.Status.StatusMessage != "Exporter unregistered" {
			t.Errorf("StatusMessage = %q, want %q", exporter.Status.StatusMessage, "Exporter unregistered")
		}
	})

	t.Run("uses provided reason as status message", func(t *testing.T) {
		exporter := &jumpstarterdevv1alpha1.Exporter{
			ObjectMeta: metav1.ObjectMeta{
				Name:       "test-exporter",
				Namespace:  "default",
				Generation: 1,
			},
			Status: jumpstarterdevv1alpha1.ExporterStatus{
				ExporterStatusValue: jumpstarterdevv1alpha1.ExporterStatusAvailable,
			},
		}

		applyUnregisterStatus(exporter, "shutting down for maintenance")

		if exporter.Status.StatusMessage != "shutting down for maintenance" {
			t.Errorf("StatusMessage = %q, want %q", exporter.Status.StatusMessage, "shutting down for maintenance")
		}
	})

	t.Run("sets Online condition to false", func(t *testing.T) {
		exporter := &jumpstarterdevv1alpha1.Exporter{
			ObjectMeta: metav1.ObjectMeta{
				Name:       "test-exporter",
				Namespace:  "default",
				Generation: 1,
			},
			Status: jumpstarterdevv1alpha1.ExporterStatus{
				ExporterStatusValue: jumpstarterdevv1alpha1.ExporterStatusAvailable,
			},
		}

		applyUnregisterStatus(exporter, "")

		condition := meta.FindStatusCondition(exporter.Status.Conditions,
			string(jumpstarterdevv1alpha1.ExporterConditionTypeOnline))
		if condition == nil {
			t.Fatal("Online condition was not set")
		}
		if condition.Status != metav1.ConditionFalse {
			t.Errorf("Online condition status = %v, want %v", condition.Status, metav1.ConditionFalse)
		}
	})

	t.Run("sets Registered condition to false with message", func(t *testing.T) {
		exporter := &jumpstarterdevv1alpha1.Exporter{
			ObjectMeta: metav1.ObjectMeta{
				Name:       "test-exporter",
				Namespace:  "default",
				Generation: 1,
			},
		}

		applyUnregisterStatus(exporter, "")

		condition := meta.FindStatusCondition(exporter.Status.Conditions,
			string(jumpstarterdevv1alpha1.ExporterConditionTypeRegistered))
		if condition == nil {
			t.Fatal("Registered condition was not set")
		}
		if condition.Status != metav1.ConditionFalse {
			t.Errorf("Registered condition status = %v, want %v", condition.Status, metav1.ConditionFalse)
		}
		if condition.Reason != "Unregister" {
			t.Errorf("Registered condition reason = %q, want %q", condition.Reason, "Unregister")
		}
		if condition.Message != "Exporter unregistered from the controller and became offline." {
			t.Errorf("Registered condition message = %q, want %q", condition.Message, "Exporter unregistered from the controller and became offline.")
		}
	})
}

func TestSyncOnlineConditionWithStatus(t *testing.T) {
	tests := []struct {
		name           string
		statusValue    string
		expectedOnline metav1.ConditionStatus
		expectedReason string
	}{
		// Online statuses (should set Online=True)
		{
			name:           "Available sets Online=True",
			statusValue:    jumpstarterdevv1alpha1.ExporterStatusAvailable,
			expectedOnline: metav1.ConditionTrue,
			expectedReason: "StatusReported",
		},
		{
			name:           "LeaseReady sets Online=True",
			statusValue:    jumpstarterdevv1alpha1.ExporterStatusLeaseReady,
			expectedOnline: metav1.ConditionTrue,
			expectedReason: "StatusReported",
		},
		{
			name:           "BeforeLeaseHook sets Online=True",
			statusValue:    jumpstarterdevv1alpha1.ExporterStatusBeforeLeaseHook,
			expectedOnline: metav1.ConditionTrue,
			expectedReason: "StatusReported",
		},
		{
			name:           "AfterLeaseHook sets Online=True",
			statusValue:    jumpstarterdevv1alpha1.ExporterStatusAfterLeaseHook,
			expectedOnline: metav1.ConditionTrue,
			expectedReason: "StatusReported",
		},
		{
			name:           "BeforeLeaseHookFailed sets Online=True (online but hook failed)",
			statusValue:    jumpstarterdevv1alpha1.ExporterStatusBeforeLeaseHookFailed,
			expectedOnline: metav1.ConditionTrue,
			expectedReason: "StatusReported",
		},
		{
			name:           "AfterLeaseHookFailed sets Online=True (online but hook failed)",
			statusValue:    jumpstarterdevv1alpha1.ExporterStatusAfterLeaseHookFailed,
			expectedOnline: metav1.ConditionTrue,
			expectedReason: "StatusReported",
		},
		// Offline statuses (should set Online=False)
		{
			name:           "Offline sets Online=False",
			statusValue:    jumpstarterdevv1alpha1.ExporterStatusOffline,
			expectedOnline: metav1.ConditionFalse,
			expectedReason: "Offline",
		},
		{
			name:           "Unspecified sets Online=False",
			statusValue:    jumpstarterdevv1alpha1.ExporterStatusUnspecified,
			expectedOnline: metav1.ConditionFalse,
			expectedReason: "Offline",
		},
		{
			name:           "Empty string sets Online=False",
			statusValue:    "",
			expectedOnline: metav1.ConditionFalse,
			expectedReason: "Offline",
		},
	}

	for _, tt := range tests {
		t.Run(tt.name, func(t *testing.T) {
			exporter := &jumpstarterdevv1alpha1.Exporter{
				ObjectMeta: metav1.ObjectMeta{
					Name:       "test-exporter",
					Namespace:  "default",
					Generation: 1,
				},
				Status: jumpstarterdevv1alpha1.ExporterStatus{
					ExporterStatusValue: tt.statusValue,
					StatusMessage:       "test message",
				},
			}

			syncOnlineConditionWithStatus(exporter)

			condition := meta.FindStatusCondition(exporter.Status.Conditions,
				string(jumpstarterdevv1alpha1.ExporterConditionTypeOnline))

			if condition == nil {
				t.Fatal("Online condition was not set")
			}

			if condition.Status != tt.expectedOnline {
				t.Errorf("Online condition status = %v, want %v", condition.Status, tt.expectedOnline)
			}

			if condition.Reason != tt.expectedReason {
				t.Errorf("Online condition reason = %q, want %q", condition.Reason, tt.expectedReason)
			}

			if condition.ObservedGeneration != exporter.Generation {
				t.Errorf("ObservedGeneration = %d, want %d", condition.ObservedGeneration, exporter.Generation)
			}
		})
	}
}

func TestListenQueueCompareAndDeleteOnStreamError(t *testing.T) {
	svc := &ControllerService{}
	leaseName := "test-lease-stream-error"

	wrapper := &listenQueue{ch: make(chan *pb.ListenResponse, 8), done: make(chan struct{})}
	svc.swapListenQueue(leaseName, wrapper)

	t.Run("queue is deleted when no reconnect replaced it", func(t *testing.T) {
		svc.listenQueues.CompareAndDelete(leaseName, wrapper)

		if _, ok := svc.listenQueues.Load(leaseName); ok {
			t.Fatal("queue should be deleted when it is still the same instance")
		}
	})

	t.Run("queue survives when a reconnecting Listen replaced it", func(t *testing.T) {
		newWrapper := &listenQueue{ch: make(chan *pb.ListenResponse, 8), done: make(chan struct{})}
		svc.swapListenQueue(leaseName, newWrapper)

		svc.listenQueues.CompareAndDelete(leaseName, wrapper)

		got, ok := svc.listenQueues.Load(leaseName)
		if !ok {
			t.Fatal("queue was deleted even though a new Listen replaced it")
		}
		if got != newWrapper {
			t.Fatal("queue was replaced with something unexpected")
		}
	})
}

func TestListenQueueCompareAndDeleteOnCleanShutdown(t *testing.T) {
	svc := &ControllerService{}
	leaseName := "test-lease-shutdown"

	wrapper := &listenQueue{ch: make(chan *pb.ListenResponse, 8), done: make(chan struct{})}
	svc.swapListenQueue(leaseName, wrapper)

	svc.listenQueues.CompareAndDelete(leaseName, wrapper)

	if _, ok := svc.listenQueues.Load(leaseName); ok {
		t.Fatal("queue should be removed on clean shutdown")
	}
}

func TestListenQueueReconnectCreatesNewChannel(t *testing.T) {
	svc := &ControllerService{}
	leaseName := "test-lease-reconnect"

	originalWrapper := &listenQueue{
		ch:   make(chan *pb.ListenResponse, 8),
		done: make(chan struct{}),
	}
	svc.swapListenQueue(leaseName, originalWrapper)

	newWrapper := &listenQueue{
		ch:   make(chan *pb.ListenResponse, 8),
		done: make(chan struct{}),
	}
	svc.swapListenQueue(leaseName, newWrapper)

	v, ok := svc.listenQueues.Load(leaseName)
	if !ok {
		t.Fatal("queue entry should still exist")
	}
	current := v.(*listenQueue)
	if current.ch == originalWrapper.ch {
		t.Fatal("reconnecting Listen must use a new channel, not the old one")
	}
	if current != newWrapper {
		t.Fatal("queue entry should be the new wrapper")
	}

	select {
	case <-originalWrapper.done:
	default:
		t.Fatal("original wrapper done channel should be closed after swap")
	}
}

func TestListenQueueDialTokenDeliveredToNewListener(t *testing.T) {
	svc := &ControllerService{}
	leaseName := "test-lease-dial-token"

	g1 := &listenQueue{ch: make(chan *pb.ListenResponse, 8), done: make(chan struct{})}
	svc.swapListenQueue(leaseName, g1)

	g2 := &listenQueue{ch: make(chan *pb.ListenResponse, 8), done: make(chan struct{})}
	svc.swapListenQueue(leaseName, g2)

	response := &pb.ListenResponse{RouterEndpoint: "test-endpoint", RouterToken: "test-token"}
	err := svc.sendToListener(context.Background(), leaseName, response)
	if err != nil {
		t.Fatalf("sendToListener should succeed for active queue: %v", err)
	}

	select {
	case got := <-g2.ch:
		if got.RouterEndpoint != "test-endpoint" || got.RouterToken != "test-token" {
			t.Fatal("dial token was corrupted")
		}
	default:
		t.Fatal("dial token was not delivered to the new listener")
	}

	select {
	case <-g1.ch:
		t.Fatal("dial token was delivered to the old listener")
	default:
	}
}

func TestListenQueueReconnectPreventsStaleCleanup(t *testing.T) {
	svc := &ControllerService{}
	leaseName := "test-lease-stale-cleanup"

	originalWrapper := &listenQueue{
		ch:   make(chan *pb.ListenResponse, 8),
		done: make(chan struct{}),
	}
	svc.swapListenQueue(leaseName, originalWrapper)

	reconnectWrapper := &listenQueue{
		ch:   make(chan *pb.ListenResponse, 8),
		done: make(chan struct{}),
	}
	svc.swapListenQueue(leaseName, reconnectWrapper)

	// Original wrapper's deferred CompareAndDelete should be a no-op.
	svc.listenQueues.CompareAndDelete(leaseName, originalWrapper)

	got, ok := svc.listenQueues.Load(leaseName)
	if !ok {
		t.Fatal("stale Listen cleanup deleted queue that reconnected Listen is using")
	}
	if got != reconnectWrapper {
		t.Fatal("queue entry does not match the reconnected wrapper")
	}

	token := &pb.ListenResponse{RouterEndpoint: "ep", RouterToken: testRouterToken}
	reconnectWrapper.ch <- token

	select {
	case msg := <-reconnectWrapper.ch:
		if msg.RouterEndpoint != "ep" || msg.RouterToken != testRouterToken {
			t.Fatal("token was corrupted after stale cleanup attempt")
		}
	default:
		t.Fatal("token was lost after stale cleanup attempt")
	}
}

func TestListenQueueConcurrentSwapSupersedes(t *testing.T) {
	svc := &ControllerService{}
	leaseName := "test-lease-concurrent-swap"

	g1 := &listenQueue{ch: make(chan *pb.ListenResponse, 8), done: make(chan struct{})}
	svc.swapListenQueue(leaseName, g1)

	g2 := &listenQueue{ch: make(chan *pb.ListenResponse, 8), done: make(chan struct{})}
	svc.swapListenQueue(leaseName, g2)

	g3 := &listenQueue{ch: make(chan *pb.ListenResponse, 8), done: make(chan struct{})}
	svc.swapListenQueue(leaseName, g3)

	// G1 and G2 should both have their done channels closed.
	select {
	case <-g1.done:
	default:
		t.Fatal("G1 done channel should be closed")
	}
	select {
	case <-g2.done:
	default:
		t.Fatal("G2 done channel should be closed")
	}

	// G3 should still be active.
	select {
	case <-g3.done:
		t.Fatal("G3 done channel should not be closed")
	default:
	}

	// G1 and G2 deferred CompareAndDelete are no-ops.
	svc.listenQueues.CompareAndDelete(leaseName, g1)
	svc.listenQueues.CompareAndDelete(leaseName, g2)

	got, ok := svc.listenQueues.Load(leaseName)
	if !ok {
		t.Fatal("queue was deleted by stale CompareAndDelete")
	}
	if got != g3 {
		t.Fatal("queue entry does not match G3")
	}
}

func TestListenQueueStaleReaderConsumesDialToken(t *testing.T) {
	svc := &ControllerService{}
	leaseName := "test-lease-stale-reader"

	g1Queue := &listenQueue{
		ch:   make(chan *pb.ListenResponse, 8),
		done: make(chan struct{}),
	}
	svc.swapListenQueue(leaseName, g1Queue)

	g2Queue := &listenQueue{
		ch:   make(chan *pb.ListenResponse, 8),
		done: make(chan struct{}),
	}
	svc.swapListenQueue(leaseName, g2Queue)

	token := &pb.ListenResponse{RouterEndpoint: "ep", RouterToken: testRouterToken}
	err := svc.sendToListener(context.Background(), leaseName, token)
	if err != nil {
		t.Fatalf("sendToListener should succeed for active queue: %v", err)
	}

	select {
	case <-g1Queue.done:
	default:
		t.Fatal("G1 done channel should be closed after swap")
	}

	select {
	case <-g1Queue.ch:
		t.Fatal("stale reader G1 consumed the dial token")
	default:
	}

	select {
	case got := <-g2Queue.ch:
		if got.RouterEndpoint != "ep" || got.RouterToken != testRouterToken {
			t.Fatal("token received by G2 was corrupted")
		}
	default:
		t.Fatal("active reader G2 did not receive the dial token")
	}
}

func TestListenQueueStaleReaderAlwaysDetectsSupersession(t *testing.T) {
	iterations := 100

	for i := range iterations {
		svc := &ControllerService{}
		leaseName := "test-lease-concurrent"

		g1Queue := &listenQueue{
			ch:   make(chan *pb.ListenResponse, 8),
			done: make(chan struct{}),
		}
		svc.swapListenQueue(leaseName, g1Queue)

		g2Queue := &listenQueue{
			ch:   make(chan *pb.ListenResponse, 8),
			done: make(chan struct{}),
		}
		svc.swapListenQueue(leaseName, g2Queue)

		err := svc.sendToListener(context.Background(), leaseName, &pb.ListenResponse{
			RouterEndpoint: "ep", RouterToken: testRouterToken,
		})
		if err != nil {
			t.Fatalf("iteration %d: sendToListener should succeed: %v", i, err)
		}

		select {
		case <-g1Queue.done:
		default:
			t.Fatalf("iteration %d: g1 done channel should be closed after supersession", i)
		}

		select {
		case <-g1Queue.ch:
			t.Fatalf("iteration %d: stale reader g1 consumed a token after supersession", i)
		default:
		}
	}
}

func TestDialRejectsSupersededQueue(t *testing.T) {
	q := &listenQueue{
		ch:   make(chan *pb.ListenResponse, 8),
		done: make(chan struct{}),
	}
	close(q.done)

	response := &pb.ListenResponse{RouterEndpoint: "ep", RouterToken: testRouterToken}

	rejected := false
	select {
	case <-q.done:
		rejected = true
	default:
	}
	if !rejected {
		select {
		case <-q.done:
			rejected = true
		case q.ch <- response:
		}
	}

	if !rejected {
		t.Fatal("dial must reject send to a queue whose done channel is closed")
	}

	select {
	case <-q.ch:
		t.Fatal("token should not have been buffered in a superseded queue")
	default:
	}
}

func TestDialWithPreSwapReferenceNeverSendsToStaleQueue(t *testing.T) {
	iterations := 500

	for i := range iterations {
		svc := &ControllerService{}
		leaseName := "test-lease-pre-swap-ref"

		g1 := &listenQueue{
			ch:   make(chan *pb.ListenResponse, 8),
			done: make(chan struct{}),
		}
		svc.swapListenQueue(leaseName, g1)

		g2 := &listenQueue{
			ch:   make(chan *pb.ListenResponse, 8),
			done: make(chan struct{}),
		}
		svc.swapListenQueue(leaseName, g2)

		response := &pb.ListenResponse{RouterEndpoint: "ep", RouterToken: testRouterToken}

		err := svc.sendToListener(context.Background(), leaseName, response)
		if err != nil {
			t.Fatalf("iteration %d: sendToListener should succeed for active g2: %v", i, err)
		}

		select {
		case <-g1.ch:
			t.Fatalf("iteration %d: dial sent to stale queue g1", i)
		default:
		}

		select {
		case got := <-g2.ch:
			if got.RouterEndpoint != "ep" || got.RouterToken != testRouterToken {
				t.Fatalf("iteration %d: token corrupted on g2", i)
			}
		default:
			t.Fatalf("iteration %d: token not delivered to active g2", i)
		}
	}
}

func TestDialSendsTokenViaServiceMethod(t *testing.T) {
	svc := &ControllerService{}
	leaseName := "test-lease-dial-method"

	q := &listenQueue{
		ch:   make(chan *pb.ListenResponse, 8),
		done: make(chan struct{}),
	}
	svc.swapListenQueue(leaseName, q)

	response := &pb.ListenResponse{RouterEndpoint: "ep", RouterToken: testRouterToken}

	err := svc.sendToListener(context.Background(), leaseName, response)
	if err != nil {
		t.Fatalf("sendToListener should succeed for active queue: %v", err)
	}

	select {
	case got := <-q.ch:
		if got.RouterEndpoint != "ep" || got.RouterToken != testRouterToken {
			t.Fatal("token was corrupted")
		}
	default:
		t.Fatal("token was not delivered")
	}
}

func TestDialSendToListenerRejectsSupersededQueue(t *testing.T) {
	svc := &ControllerService{}
	leaseName := "test-lease-dial-method-superseded"

	g1 := &listenQueue{
		ch:   make(chan *pb.ListenResponse, 8),
		done: make(chan struct{}),
	}
	svc.swapListenQueue(leaseName, g1)

	g2 := &listenQueue{
		ch:   make(chan *pb.ListenResponse, 8),
		done: make(chan struct{}),
	}
	svc.swapListenQueue(leaseName, g2)

	response := &pb.ListenResponse{RouterEndpoint: "ep", RouterToken: testRouterToken}

	err := svc.sendToListener(context.Background(), leaseName, response)
	if err != nil {
		t.Fatalf("sendToListener should succeed for the new active queue: %v", err)
	}

	select {
	case <-g1.ch:
		t.Fatal("token was delivered to superseded queue g1")
	default:
	}

	select {
	case got := <-g2.ch:
		if got.RouterEndpoint != "ep" || got.RouterToken != testRouterToken {
			t.Fatal("token was corrupted")
		}
	default:
		t.Fatal("token was not delivered to active queue g2")
	}
}

func TestDialSendToListenerRejectsNoListener(t *testing.T) {
	svc := &ControllerService{}

	response := &pb.ListenResponse{RouterEndpoint: "ep", RouterToken: testRouterToken}
	err := svc.sendToListener(context.Background(), "nonexistent-lease", response)
	if err == nil {
		t.Fatal("sendToListener should return error when no listener exists")
	}
}

func TestDialSendToListenerRejectsDoneQueue(t *testing.T) {
	svc := &ControllerService{}
	leaseName := "test-lease-done-queue"

	q := &listenQueue{
		ch:   make(chan *pb.ListenResponse, 8),
		done: make(chan struct{}),
	}
	svc.swapListenQueue(leaseName, q)
	q.closeDone()

	response := &pb.ListenResponse{RouterEndpoint: "ep", RouterToken: testRouterToken}
	err := svc.sendToListener(context.Background(), leaseName, response)
	if err == nil {
		t.Fatal("sendToListener should return error for done queue")
	}

	select {
	case <-q.ch:
		t.Fatal("token should not be buffered in a done queue")
	default:
	}
}

func TestDialSendToListenerSerializesWithSwap(t *testing.T) {
	// Verify that swapListenQueue followed by sendToListener always delivers
	// to the new queue (or returns an error), never to the superseded queue.
	// This tests the scenario where the swap completes before the send.
	iterations := 500

	for i := range iterations {
		svc := &ControllerService{}
		leaseName := "test-lease-serialized"

		g1 := &listenQueue{
			ch:   make(chan *pb.ListenResponse, 8),
			done: make(chan struct{}),
		}
		svc.swapListenQueue(leaseName, g1)

		g2 := &listenQueue{
			ch:   make(chan *pb.ListenResponse, 8),
			done: make(chan struct{}),
		}

		svc.swapListenQueue(leaseName, g2)

		response := &pb.ListenResponse{RouterEndpoint: "ep", RouterToken: testRouterToken}
		err := svc.sendToListener(context.Background(), leaseName, response)
		if err != nil {
			t.Fatalf("iteration %d: sendToListener should succeed for active g2: %v", i, err)
		}

		select {
		case <-g1.ch:
			t.Fatalf("iteration %d: token delivered to superseded g1", i)
		default:
		}

		select {
		case got := <-g2.ch:
			if got.RouterEndpoint != "ep" || got.RouterToken != testRouterToken {
				t.Fatalf("iteration %d: token corrupted on g2", i)
			}
		default:
			t.Fatalf("iteration %d: token not delivered to active g2", i)
		}
	}
}

func TestDialSendToListenerConcurrentWithSwapNeverLandsOnSuperseded(t *testing.T) {
	// Race swapListenQueue against sendToListener using goroutines.
	// The per-lease mutex guarantees that the Load+send in sendToListener
	// is atomic with respect to the Swap+closeDone in swapListenQueue.
	// When sendToListener acquires the lock first, it sends to g1 (which
	// is still current -- a valid send). When swapListenQueue acquires
	// first, sendToListener sees g2 as the current queue.
	//
	// The invariant: if sendToListener returns nil, the done channel of the
	// queue it sent to was NOT closed at the time of the send (guaranteed by
	// the lock preventing concurrent swap+closeDone).
	iterations := 500
	sentToG1 := 0
	sentToG2 := 0
	rejected := 0

	for i := range iterations {
		svc := &ControllerService{}
		leaseName := "test-lease-concurrent-serial"

		g1 := &listenQueue{
			ch:   make(chan *pb.ListenResponse, 8),
			done: make(chan struct{}),
		}
		svc.swapListenQueue(leaseName, g1)

		g2 := &listenQueue{
			ch:   make(chan *pb.ListenResponse, 8),
			done: make(chan struct{}),
		}

		swapDone := make(chan struct{})
		sendResult := make(chan error, 1)

		go func() {
			defer close(swapDone)
			svc.swapListenQueue(leaseName, g2)
		}()
		go func() {
			sendResult <- svc.sendToListener(context.Background(), leaseName, &pb.ListenResponse{
				RouterEndpoint: "ep", RouterToken: testRouterToken,
			})
		}()

		<-swapDone
		sendErr := <-sendResult

		if sendErr != nil {
			rejected++
			continue
		}

		onG1 := false
		select {
		case <-g1.ch:
			onG1 = true
			sentToG1++
		default:
		}
		onG2 := false
		select {
		case <-g2.ch:
			onG2 = true
			sentToG2++
		default:
		}

		if !onG1 && !onG2 {
			t.Fatalf("iteration %d: send succeeded but token is lost", i)
		}
		if onG1 && onG2 {
			t.Fatalf("iteration %d: token duplicated across queues", i)
		}
	}

	if sentToG1+sentToG2+rejected != iterations {
		t.Fatalf("accounting error: g1=%d g2=%d rejected=%d total=%d",
			sentToG1, sentToG2, rejected, sentToG1+sentToG2+rejected)
	}
}

func TestListenQueueDoneClosedOnNormalExit(t *testing.T) {
	q := &listenQueue{
		ch:        make(chan *pb.ListenResponse, 8),
		done:      make(chan struct{}),
		closeOnce: sync.Once{},
	}

	q.closeDone()

	select {
	case <-q.done:
	default:
		t.Fatal("done channel should be closed after closeDone is called")
	}

	q.closeDone()

	select {
	case <-q.done:
	default:
		t.Fatal("done channel should remain closed after duplicate closeDone call")
	}
}

func TestListenQueueSupersessionSignaling(t *testing.T) {
	svc := &ControllerService{}
	leaseName := "test-lease-supersession"

	g1Queue := &listenQueue{
		ch:   make(chan *pb.ListenResponse, 8),
		done: make(chan struct{}),
	}
	svc.swapListenQueue(leaseName, g1Queue)

	g2Queue := &listenQueue{
		ch:   make(chan *pb.ListenResponse, 8),
		done: make(chan struct{}),
	}
	svc.swapListenQueue(leaseName, g2Queue)

	// Verify G1's done channel is closed.
	select {
	case <-g1Queue.done:
		// expected
	default:
		t.Fatal("G1 done channel was not closed after supersession")
	}

	// Verify G2's done channel is still open.
	select {
	case <-g2Queue.done:
		t.Fatal("G2 done channel should not be closed")
	default:
		// expected
	}

	// CompareAndDelete by G1 should be a no-op (G2 is current).
	svc.listenQueues.CompareAndDelete(leaseName, g1Queue)
	v, ok := svc.listenQueues.Load(leaseName)
	if !ok {
		t.Fatal("G1 cleanup deleted the queue that G2 owns")
	}
	if v != g2Queue {
		t.Fatal("queue entry does not match G2's queue")
	}
}

func TestListenQueueDoneClosedBeforeMapDelete(t *testing.T) {
	svc := &ControllerService{}
	leaseName := "test-lease-defer-order"

	wrapper := &listenQueue{
		ch:   make(chan *pb.ListenResponse, 8),
		done: make(chan struct{}),
	}
	svc.swapListenQueue(leaseName, wrapper)

	v, ok := svc.listenQueues.Load(leaseName)
	if !ok {
		t.Fatal("queue entry should exist")
	}
	q := v.(*listenQueue)

	q.closeDone()
	svc.listenQueues.CompareAndDelete(leaseName, wrapper)

	// The Dial that loaded q before cleanup must see done is closed.
	select {
	case <-q.done:
		// correct: Dial detects the listener exited
	default:
		t.Fatal("Dial did not detect listener exit via done channel")
	}

	// Map entry should be removed.
	if _, ok := svc.listenQueues.Load(leaseName); ok {
		t.Fatal("map entry should be removed after cleanup")
	}
}

func TestListenQueueDoneClosedBeforeMapDeleteWithConcurrentDial(t *testing.T) {
	svc := &ControllerService{}
	leaseName := "test-lease-defer-order-concurrent"

	wrapper := &listenQueue{
		ch:   make(chan *pb.ListenResponse, 8),
		done: make(chan struct{}),
	}
	svc.swapListenQueue(leaseName, wrapper)

	wrapper.closeDone()

	response := &pb.ListenResponse{RouterEndpoint: "ep", RouterToken: testRouterToken}
	err := svc.sendToListener(context.Background(), leaseName, response)
	if err == nil {
		t.Fatal("sendToListener should return error when done is closed before map delete")
	}

	svc.listenQueues.CompareAndDelete(leaseName, wrapper)

	select {
	case <-wrapper.ch:
		t.Fatal("token should not be buffered in a queue whose done was closed first")
	default:
	}
}

func TestListenQueueDialReturnsUnavailableWhenNoListener(t *testing.T) {
	svc := &ControllerService{}
	leaseName := "nonexistent-lease"

	err := svc.sendToListener(context.Background(), leaseName, &pb.ListenResponse{
		RouterEndpoint: "ep", RouterToken: testRouterToken,
	})
	if err == nil {
		t.Fatal("sendToListener should return error for nonexistent lease")
	}
	st, ok := status.FromError(err)
	if !ok {
		t.Fatalf("expected gRPC status error, got %v", err)
	}
	if st.Code() != codes.Unavailable {
		t.Fatalf("expected codes.Unavailable, got %v", st.Code())
	}
}

func TestListenQueueDialReturnsUnavailableWhenDoneClosed(t *testing.T) {
	svc := &ControllerService{}
	leaseName := "test-lease-done-closed"

	q := &listenQueue{
		ch:   make(chan *pb.ListenResponse, 8),
		done: make(chan struct{}),
	}
	svc.swapListenQueue(leaseName, q)
	q.closeDone()

	err := svc.sendToListener(context.Background(), leaseName, &pb.ListenResponse{
		RouterEndpoint: "ep", RouterToken: testRouterToken,
	})
	if err == nil {
		t.Fatal("sendToListener should return error for done queue")
	}
	st, ok := status.FromError(err)
	if !ok {
		t.Fatalf("expected gRPC status error, got %v", err)
	}
	if st.Code() != codes.Unavailable {
		t.Fatalf("expected codes.Unavailable, got %v", st.Code())
	}
}

func TestListenQueueContextCancellationExitsListenLoop(t *testing.T) {
	wrapper := &listenQueue{
		ch:   make(chan *pb.ListenResponse, 8),
		done: make(chan struct{}),
	}

	ctx, cancel := context.WithCancel(context.Background())
	exited := make(chan struct{})

	go func() {
		defer close(exited)
		for {
			select {
			case <-ctx.Done():
				return
			case <-wrapper.done:
				return
			case <-wrapper.ch:
			}
		}
	}()

	cancel()

	select {
	case <-exited:
	case <-time.After(time.Second):
		t.Fatal("listen loop did not exit after context cancellation")
	}
}

func TestListenQueueConcurrentDialDuringReconnection(t *testing.T) {
	svc := &ControllerService{}
	leaseName := "test-lease-concurrent-dial"

	g1 := &listenQueue{
		ch:   make(chan *pb.ListenResponse, 8),
		done: make(chan struct{}),
	}
	svc.swapListenQueue(leaseName, g1)

	var deliveredCount int64
	var mu sync.Mutex

	g1ListenerDone := make(chan struct{})
	go func() {
		defer close(g1ListenerDone)
		for {
			select {
			case <-g1.done:
				return
			case <-g1.ch:
				mu.Lock()
				deliveredCount++
				mu.Unlock()
			}
		}
	}()

	dialAttempts := 50
	var dialWg sync.WaitGroup
	var rejectedCount int64
	var rejectedMu sync.Mutex
	var sentCount int64
	var sentMu sync.Mutex

	var g2 *listenQueue
	g2ListenerDone := make(chan struct{})

	for i := range dialAttempts {
		dialWg.Go(func() {
			ctx := context.Background()
			err := svc.sendToListener(ctx, leaseName, &pb.ListenResponse{
				RouterEndpoint: "ep", RouterToken: testRouterToken,
			})
			if err != nil {
				rejectedMu.Lock()
				rejectedCount++
				rejectedMu.Unlock()
				return
			}
			sentMu.Lock()
			sentCount++
			sentMu.Unlock()
		})

		if i == 25 {
			g2 = &listenQueue{
				ch:   make(chan *pb.ListenResponse, 8),
				done: make(chan struct{}),
			}
			svc.swapListenQueue(leaseName, g2)

			localG2 := g2
			go func() {
				defer close(g2ListenerDone)
				for {
					select {
					case <-localG2.done:
						return
					case <-localG2.ch:
						mu.Lock()
						deliveredCount++
						mu.Unlock()
					}
				}
			}()
		}
	}

	dialWg.Wait()

	<-g1ListenerDone

	drainCount := drainChannel(g1.ch)

	if g2 != nil {
		g2.closeDone()
		<-g2ListenerDone
		drainCount += drainChannel(g2.ch)
	}

	mu.Lock()
	delivered := deliveredCount
	mu.Unlock()
	rejectedMu.Lock()
	rejected := rejectedCount
	rejectedMu.Unlock()
	sentMu.Lock()
	sent := sentCount
	sentMu.Unlock()

	totalHandled := delivered + rejected + int64(drainCount)
	if totalHandled != int64(dialAttempts) {
		t.Fatalf("expected %d total outcomes, got %d delivered + %d rejected + %d drained = %d",
			dialAttempts, delivered, rejected, drainCount, totalHandled)
	}

	if sent != delivered+int64(drainCount) {
		t.Fatalf("sent count %d does not match delivered %d + drained %d",
			sent, delivered, drainCount)
	}

	select {
	case <-g1.done:
	default:
		t.Fatal("g1 done channel should be closed after reconnection")
	}
}

func TestListenQueueListenLoopDeliversTokensAndExitsOnDone(t *testing.T) {
	svc := &ControllerService{}
	leaseName := "test-lease-listen-loop"

	wrapper := &listenQueue{
		ch:   make(chan *pb.ListenResponse, 8),
		done: make(chan struct{}),
	}
	svc.swapListenQueue(leaseName, wrapper)

	delivered := make(chan *pb.ListenResponse, 8)
	loopExited := make(chan struct{})

	go func() {
		defer close(loopExited)
		defer svc.listenQueues.CompareAndDelete(leaseName, wrapper)
		defer wrapper.closeDone()
		for {
			select {
			case <-wrapper.done:
				for {
					select {
					case msg := <-wrapper.ch:
						delivered <- msg
					default:
						return
					}
				}
			case msg := <-wrapper.ch:
				delivered <- msg
			}
		}
	}()

	wrapper.ch <- &pb.ListenResponse{RouterEndpoint: "ep1", RouterToken: "tok1"}
	wrapper.ch <- &pb.ListenResponse{RouterEndpoint: "ep2", RouterToken: "tok2"}

	for range 2 {
		select {
		case msg := <-delivered:
			if msg.RouterEndpoint == "" || msg.RouterToken == "" {
				t.Fatal("received empty token")
			}
		case <-time.After(time.Second):
			t.Fatal("timed out waiting for token delivery")
		}
	}

	superseder := &listenQueue{
		ch:   make(chan *pb.ListenResponse, 8),
		done: make(chan struct{}),
	}
	svc.swapListenQueue(leaseName, superseder)

	select {
	case <-loopExited:
	case <-time.After(time.Second):
		t.Fatal("listen loop did not exit after supersession")
	}

	v, ok := svc.listenQueues.Load(leaseName)
	if !ok {
		t.Fatal("queue entry should still exist for superseder")
	}
	if v != superseder {
		t.Fatal("queue entry should be the superseder")
	}
}

func TestSendToListenerReturnsResourceExhaustedWithCancelledContextAndBufferFull(t *testing.T) {
	svc := &ControllerService{}
	leaseName := "test-lease-ctx-cancel-buffer-full"

	q := &listenQueue{
		ch:   make(chan *pb.ListenResponse, 8),
		done: make(chan struct{}),
	}
	svc.swapListenQueue(leaseName, q)

	for range 8 {
		q.ch <- &pb.ListenResponse{RouterEndpoint: "fill", RouterToken: "fill"}
	}

	ctx, cancel := context.WithCancel(context.Background())
	cancel()

	err := svc.sendToListener(ctx, leaseName, &pb.ListenResponse{
		RouterEndpoint: "ep", RouterToken: testRouterToken,
	})
	if err == nil {
		t.Fatal("sendToListener should return error when buffer is full")
	}

	st, ok := status.FromError(err)
	if !ok {
		t.Fatalf("expected gRPC status error, got %v", err)
	}
	if st.Code() != codes.ResourceExhausted {
		t.Fatalf("expected ResourceExhausted, got %v", st.Code())
	}
}

func TestSendToListenerReturnsImmediatelyDuringBackpressure(t *testing.T) {
	svc := &ControllerService{}
	leaseName := "test-lease-backpressure-immediate"

	q := &listenQueue{
		ch:   make(chan *pb.ListenResponse, 8),
		done: make(chan struct{}),
	}
	svc.swapListenQueue(leaseName, q)

	for range 8 {
		q.ch <- &pb.ListenResponse{RouterEndpoint: "fill", RouterToken: "fill"}
	}

	err := svc.sendToListener(context.Background(), leaseName, &pb.ListenResponse{
		RouterEndpoint: "ep", RouterToken: testRouterToken,
	})
	if err == nil {
		t.Fatal("sendToListener should return error when buffer is full")
	}

	st, ok := status.FromError(err)
	if !ok {
		t.Fatalf("expected gRPC status error, got %v", err)
	}
	if st.Code() != codes.ResourceExhausted {
		t.Fatalf("expected ResourceExhausted, got %v", st.Code())
	}
}

func TestListenQueueDialFlowSendsToActiveListener(t *testing.T) {
	svc := &ControllerService{}
	leaseName := "test-lease-dial-flow"

	wrapper := &listenQueue{
		ch:   make(chan *pb.ListenResponse, 8),
		done: make(chan struct{}),
	}
	svc.swapListenQueue(leaseName, wrapper)

	response := &pb.ListenResponse{RouterEndpoint: "dial-ep", RouterToken: "dial-tok"}
	err := svc.sendToListener(context.Background(), leaseName, response)
	if err != nil {
		t.Fatalf("sendToListener should succeed for active listener: %v", err)
	}

	select {
	case got := <-wrapper.ch:
		if got.RouterEndpoint != "dial-ep" || got.RouterToken != "dial-tok" {
			t.Fatal("received corrupted token")
		}
	default:
		t.Fatal("token was not delivered to the active listener")
	}
}

func TestLeaseLockRefCountSingleListener(t *testing.T) {
	svc := &ControllerService{}
	leaseName := "test-lease-refcount-single"

	svc.acquireLeaseLock(leaseName)

	if _, ok := svc.leaseLocks.Load(leaseName); !ok {
		t.Fatal("lease lock should exist after acquire")
	}

	svc.releaseLeaseLock(leaseName)

	if _, ok := svc.leaseLocks.Load(leaseName); ok {
		t.Fatal("lease lock should be removed when last reference is released")
	}
}

func TestLeaseLockRefCountOverlappingListeners(t *testing.T) {
	svc := &ControllerService{}
	leaseName := "test-lease-refcount-overlap"

	svc.acquireLeaseLock(leaseName)
	svc.acquireLeaseLock(leaseName)

	if _, ok := svc.leaseLocks.Load(leaseName); !ok {
		t.Fatal("lease lock should exist with two references")
	}

	svc.releaseLeaseLock(leaseName)

	if _, ok := svc.leaseLocks.Load(leaseName); !ok {
		t.Fatal("lease lock should still exist with one remaining reference")
	}

	svc.releaseLeaseLock(leaseName)

	if _, ok := svc.leaseLocks.Load(leaseName); ok {
		t.Fatal("lease lock should be removed when all references are released")
	}
}

func TestLeaseLockRefCountConcurrentAcquireRelease(t *testing.T) {
	svc := &ControllerService{}
	leaseName := "test-lease-refcount-concurrent"

	var wg sync.WaitGroup
	goroutines := 100

	for range goroutines {
		wg.Go(func() {
			svc.acquireLeaseLock(leaseName)
			svc.releaseLeaseLock(leaseName)
		})
	}

	wg.Wait()

	if _, ok := svc.leaseLocks.Load(leaseName); ok {
		t.Fatal("lease lock should be removed after all goroutines release")
	}
}

func TestLeaseLockRefCountConcurrentOverlappingListeners(t *testing.T) {
	svc := &ControllerService{}
	leaseName := "test-lease-refcount-concurrent-overlap"
	goroutines := 50

	var counter int
	var wg sync.WaitGroup
	allAcquired := sync.WaitGroup{}
	allAcquired.Add(goroutines)

	for range goroutines {
		wg.Go(func() {
			mu := svc.acquireLeaseLock(leaseName)
			defer svc.releaseLeaseLock(leaseName)

			allAcquired.Done()
			allAcquired.Wait()

			mu.Lock()
			counter++
			mu.Unlock()
		})
	}

	wg.Wait()

	if counter != goroutines {
		t.Fatalf("expected counter=%d, got %d", goroutines, counter)
	}

	if _, ok := svc.leaseLocks.Load(leaseName); ok {
		t.Fatal("lease lock should be removed after all goroutines release")
	}
}

func TestLeaseLockRefCountSameInstanceForOverlap(t *testing.T) {
	svc := &ControllerService{}
	leaseName := "test-lease-refcount-same-instance"

	lock1 := svc.acquireLeaseLock(leaseName)
	lock2 := svc.acquireLeaseLock(leaseName)

	if lock1 != lock2 {
		t.Fatal("overlapping acquires must return the same mutex")
	}

	svc.releaseLeaseLock(leaseName)
	svc.releaseLeaseLock(leaseName)
}

func TestLeaseLockPreservedWhenNewListenerTakesOver(t *testing.T) {
	svc := &ControllerService{}
	leaseName := "test-lease-lock-preserved"

	g1Mu := svc.acquireLeaseLock(leaseName)
	g1 := &listenQueue{
		ch:   make(chan *pb.ListenResponse, 8),
		done: make(chan struct{}),
	}
	svc.swapListenQueue(leaseName, g1)

	g2Mu := svc.acquireLeaseLock(leaseName)
	g2 := &listenQueue{
		ch:   make(chan *pb.ListenResponse, 8),
		done: make(chan struct{}),
	}
	svc.swapListenQueue(leaseName, g2)

	if g1Mu != g2Mu {
		t.Fatal("overlapping listeners must share the same mutex")
	}

	g1Mu.Lock()
	g1.closeDone()
	g1Mu.Unlock()
	svc.listenQueues.CompareAndDelete(leaseName, g1)
	svc.releaseLeaseLock(leaseName)

	if _, ok := svc.leaseLocks.Load(leaseName); !ok {
		t.Fatal("lease lock should be preserved when a new listener still holds a reference")
	}

	if _, ok := svc.listenQueues.Load(leaseName); !ok {
		t.Fatal("queue should still exist for the new listener")
	}

	g2Mu.Lock()
	g2.closeDone()
	g2Mu.Unlock()
	svc.listenQueues.CompareAndDelete(leaseName, g2)
	svc.releaseLeaseLock(leaseName)

	if _, ok := svc.leaseLocks.Load(leaseName); ok {
		t.Fatal("lease lock should be cleaned up when last listener releases")
	}
}

func TestSendToListenerReturnsResourceExhaustedWhenBufferFull(t *testing.T) {
	svc := &ControllerService{}
	leaseName := "test-lease-buffer-full-nonblocking"

	q := &listenQueue{
		ch:   make(chan *pb.ListenResponse, 8),
		done: make(chan struct{}),
	}
	svc.swapListenQueue(leaseName, q)

	for range 8 {
		q.ch <- &pb.ListenResponse{RouterEndpoint: "fill", RouterToken: "fill"}
	}

	err := svc.sendToListener(context.Background(), leaseName, &pb.ListenResponse{
		RouterEndpoint: "ep", RouterToken: testRouterToken,
	})
	if err == nil {
		t.Fatal("sendToListener should return error when buffer is full")
	}

	st, ok := status.FromError(err)
	if !ok {
		t.Fatalf("expected gRPC status error, got %v", err)
	}
	if st.Code() != codes.ResourceExhausted {
		t.Fatalf("expected ResourceExhausted, got %v", st.Code())
	}
}

func TestSendToListenerDoesNotBlockMutexWhenBufferFull(t *testing.T) {
	svc := &ControllerService{}
	leaseName := "test-lease-no-mutex-block"

	q := &listenQueue{
		ch:   make(chan *pb.ListenResponse, 8),
		done: make(chan struct{}),
	}
	svc.swapListenQueue(leaseName, q)

	for range 8 {
		q.ch <- &pb.ListenResponse{RouterEndpoint: "fill", RouterToken: "fill"}
	}

	sendDone := make(chan struct{})
	sendErr := make(chan error, 1)
	go func() {
		defer close(sendDone)
		sendErr <- svc.sendToListener(context.Background(), leaseName, &pb.ListenResponse{
			RouterEndpoint: "ep", RouterToken: testRouterToken,
		})
	}()

	select {
	case <-sendDone:
		if err := <-sendErr; err == nil {
			t.Fatal("sendToListener should return error when buffer is full")
		}
	case <-time.After(time.Second):
		t.Fatal("sendToListener blocked when buffer was full; mutex held too long")
	}

	swapDone := make(chan struct{})
	go func() {
		defer close(swapDone)
		g2 := &listenQueue{
			ch:   make(chan *pb.ListenResponse, 8),
			done: make(chan struct{}),
		}
		svc.swapListenQueue(leaseName, g2)
	}()

	select {
	case <-swapDone:
	case <-time.After(time.Second):
		t.Fatal("swapListenQueue blocked because sendToListener held the mutex on full buffer")
	}
}

func TestSwapNotBlockedWhenBufferFull(t *testing.T) {
	svc := &ControllerService{}
	leaseName := "test-no-deadlock-chain"

	g1 := &listenQueue{
		ch:   make(chan *pb.ListenResponse, 8),
		done: make(chan struct{}),
	}
	svc.swapListenQueue(leaseName, g1)

	for range 8 {
		g1.ch <- &pb.ListenResponse{RouterEndpoint: "fill", RouterToken: "fill"}
	}

	err := svc.sendToListener(context.Background(), leaseName, &pb.ListenResponse{
		RouterEndpoint: "ep", RouterToken: testRouterToken,
	})
	if err == nil {
		t.Fatal("sendToListener should return error when buffer is full")
	}
	st, ok := status.FromError(err)
	if !ok {
		t.Fatalf("expected gRPC status error, got %v", err)
	}
	if st.Code() != codes.ResourceExhausted {
		t.Fatalf("expected ResourceExhausted, got %v", st.Code())
	}

	g2 := &listenQueue{
		ch:   make(chan *pb.ListenResponse, 8),
		done: make(chan struct{}),
	}
	swapDone := make(chan struct{})
	go func() {
		defer close(swapDone)
		svc.swapListenQueue(leaseName, g2)
	}()

	select {
	case <-swapDone:
	case <-time.After(2 * time.Second):
		t.Fatal("swapListenQueue should not be blocked when sendToListener returned immediately")
	}

	select {
	case <-g1.done:
	default:
		t.Fatal("g1 done channel should be closed after swap")
	}

	v, loaded := svc.listenQueues.Load(leaseName)
	if !loaded {
		t.Fatal("queue should exist for g2")
	}
	if v != g2 {
		t.Fatal("active queue should be g2")
	}
}

func TestListenQueueDrainsBufferedTokensOnSupersession(t *testing.T) {
	svc := &ControllerService{}
	leaseName := "test-lease-drain-on-supersession"

	wrapper := &listenQueue{
		ch:   make(chan *pb.ListenResponse, 8),
		done: make(chan struct{}),
	}
	svc.swapListenQueue(leaseName, wrapper)

	err := svc.sendToListener(context.Background(), leaseName, &pb.ListenResponse{
		RouterEndpoint: "ep1", RouterToken: "tok1",
	})
	if err != nil {
		t.Fatalf("first sendToListener failed: %v", err)
	}
	err = svc.sendToListener(context.Background(), leaseName, &pb.ListenResponse{
		RouterEndpoint: "ep2", RouterToken: "tok2",
	})
	if err != nil {
		t.Fatalf("second sendToListener failed: %v", err)
	}

	superseder := &listenQueue{
		ch:   make(chan *pb.ListenResponse, 8),
		done: make(chan struct{}),
	}
	svc.swapListenQueue(leaseName, superseder)

	select {
	case <-wrapper.done:
	default:
		t.Fatal("wrapper.done should be closed after supersession")
	}

	if len(wrapper.ch) != 2 {
		t.Fatalf("expected 2 buffered tokens before drain, got %d", len(wrapper.ch))
	}

	drained := drainChannel(wrapper.ch)
	if drained != 2 {
		t.Fatalf("expected 2 tokens to drain from superseded queue, got %d", drained)
	}
}

func TestListenQueueListenLoopDrainsOnSupersession(t *testing.T) {
	wrapper := &listenQueue{
		ch:   make(chan *pb.ListenResponse, 8),
		done: make(chan struct{}),
	}

	wrapper.ch <- &pb.ListenResponse{RouterEndpoint: "ep1", RouterToken: "tok1"}
	wrapper.ch <- &pb.ListenResponse{RouterEndpoint: "ep2", RouterToken: "tok2"}

	wrapper.closeDone()

	delivered := make(chan *pb.ListenResponse, 8)
	loopExited := make(chan struct{})

	go func() {
		defer close(loopExited)
		for {
			select {
			case <-wrapper.done:
				for {
					select {
					case msg := <-wrapper.ch:
						delivered <- msg
					default:
						return
					}
				}
			case msg := <-wrapper.ch:
				delivered <- msg
			}
		}
	}()

	select {
	case <-loopExited:
	case <-time.After(time.Second):
		t.Fatal("listen loop did not exit after done was closed")
	}

	close(delivered)
	var count int
	for range delivered {
		count++
	}
	if count != 2 {
		t.Fatalf("expected 2 drained tokens from listen loop, got %d", count)
	}
}

// withCapturedLog creates a buffer-backed logr.Logger for use in tests and
// returns the buffer plus a context enriched with that logger. It does NOT
// mutate the global logf.Log, so tests are isolated from each other.
func withCapturedLog(t *testing.T) (*bytes.Buffer, context.Context) {
	t.Helper()
	var buf bytes.Buffer
	logger := ctrlzap.New(ctrlzap.UseDevMode(true), ctrlzap.WriteTo(&buf))
	ctx := logf.IntoContext(context.Background(), logger)
	return &buf, ctx
}

// TestRouterAuthenticateNoTokenLeak verifies that when the router's Stream
// method logs an authentication failure, the raw JWT token value never appears
// in the log output. This exercises the same code path as the real Stream
// method: authenticate -> fail -> logger.Info("router authentication failed").
func TestRouterAuthenticateNoTokenLeak(t *testing.T) {
	const sensitiveToken = "header.payload.signature-secret-value"

	buf, baseCtx := withCapturedLog(t)

	// Build a context with gRPC metadata carrying the bogus bearer token
	// and a peer address (like a real gRPC connection).
	md := metadata.Pairs("authorization", "Bearer "+sensitiveToken)
	ctx := metadata.NewIncomingContext(baseCtx, md)
	ctx = grpcpeer.NewContext(ctx, &grpcpeer.Peer{
		Addr: fakeAddr{network: "tcp", addr: "10.0.0.1:5555"},
	})

	// Reproduce the exact logging path from RouterService.Stream:
	//   ctx = jlog.LogContext(stream.Context())
	//   logger := log.FromContext(ctx)
	//   _, _, err := s.authenticate(ctx)
	//   logger.Info("router authentication failed", "error", err.Error())
	ctx = jlog.LogContext(ctx)
	logger := logf.FromContext(ctx)

	svc := &RouterService{}
	_, _, err := svc.authenticate(ctx)
	if err == nil {
		t.Fatal("expected authenticate to fail with an invalid token, but it succeeded")
	}

	// This is the exact log call from RouterService.Stream:
	logger.Info("router authentication failed", "error", err.Error())

	logged := buf.String()

	// The log MUST contain the auth failure message.
	if !strings.Contains(logged, "router authentication failed") {
		t.Errorf("expected 'router authentication failed' in log, got:\n%s", logged)
	}
	// The log MUST contain the peer IP.
	if !strings.Contains(logged, "10.0.0.1") {
		t.Errorf("expected peer IP in log, got:\n%s", logged)
	}
	// The log MUST NOT contain the raw JWT token value.
	if strings.Contains(logged, sensitiveToken) {
		t.Errorf("JWT token value was leaked in log output:\n%s", logged)
	}
}

// TestRouterAuthenticateReturnsUnauthenticated verifies the error code
// returned for an invalid JWT is codes.Unauthenticated (not InvalidArgument).
func TestRouterAuthenticateReturnsUnauthenticated(t *testing.T) {
	md := metadata.Pairs("authorization", "Bearer invalid.jwt.token")
	ctx := metadata.NewIncomingContext(context.Background(), md)

	svc := &RouterService{}
	_, _, err := svc.authenticate(ctx)
	if err == nil {
		t.Fatal("expected error, got nil")
	}

	st, ok := status.FromError(err)
	if !ok {
		t.Fatalf("expected gRPC status error, got %T: %v", err, err)
	}
	if st.Code() != codes.Unauthenticated {
		t.Errorf("expected codes.Unauthenticated, got %v", st.Code())
	}
}

// TestRouterAuthenticateMissingMetadata verifies that when no authorization
// metadata is present, authenticate() returns codes.Unauthenticated.
func TestRouterAuthenticateMissingMetadata(t *testing.T) {
	svc := &RouterService{}
	_, _, err := svc.authenticate(context.Background())
	if err == nil {
		t.Fatal("expected error for missing metadata, got nil")
	}

	st, ok := status.FromError(err)
	if !ok {
		t.Fatalf("expected gRPC status error, got %T: %v", err, err)
	}
	if st.Code() != codes.Unauthenticated {
		t.Errorf("expected codes.Unauthenticated, got %v", st.Code())
	}
}

// ---------------------------------------------------------------------------
// fakeAddr implements net.Addr for test peer injection.
// ---------------------------------------------------------------------------

type fakeAddr struct {
	network string
	addr    string
}

func (a fakeAddr) Network() string { return a.network }
func (a fakeAddr) String() string  { return a.addr }

// ---------------------------------------------------------------------------
// Verify that controller-service methods do NOT double-log auth failures.
// The auth helpers in auth/auth.go own the auth-failure logging; the
// controller_service RPC methods should NOT add their own log lines.
// We verify this by grep-ing the source file rather than using runtime tests
// (the auth layer needs mocks that require envtest).
// ---------------------------------------------------------------------------

func TestControllerServiceAuthMethodsDoNotLogAuthFailures(t *testing.T) {
	// Auth-failure logging lives exclusively in auth/auth.go.
	// The RPC methods in controller_service.go must NOT duplicate those
	// log lines. We enforce this by scanning the source for forbidden
	// auth-failure log strings.
	_, thisFile, _, ok := runtime.Caller(0)
	if !ok {
		t.Fatal("failed to resolve test file path")
	}
	svcPath := filepath.Join(filepath.Dir(thisFile), "controller_service.go")
	b, err := os.ReadFile(svcPath)
	if err != nil {
		t.Fatalf("failed to read controller_service.go: %v", err)
	}
	src := string(b)
	for _, forbidden := range []string{
		"client authentication failed",
		"exporter authentication failed",
		"unable to authenticate",
	} {
		if strings.Contains(src, forbidden) {
			t.Errorf("found duplicate auth-failure logging in controller_service.go: %q", forbidden)
		}
	}
}

// ---------------------------------------------------------------------------
// End-to-end auth-failure logging through ControllerService RPCs.
//
// These tests drive real RPC methods with a failing authenticator and verify
// that the auth failure is logged (by the auth package) with the peer address.
// They guard against regressions where ControllerService bypasses the auth
// package and auth failures produce no log output at all.
// ---------------------------------------------------------------------------

type failingAuthenticator struct{ err error }

func (f *failingAuthenticator) AuthenticateContext(_ context.Context) (*authenticator.Response, bool, error) {
	return nil, false, f.err
}

type noopAttributesGetter struct{}

func (noopAttributesGetter) ContextAttributes(_ context.Context, _ user.Info) (authorizer.Attributes, error) {
	return nil, nil
}

type noopAuthorizer struct{}

func (noopAuthorizer) Authorize(_ context.Context, _ authorizer.Attributes) (authorizer.Decision, string, error) {
	return authorizer.DecisionNoOpinion, "", nil
}

// passingAuthenticator always authenticates successfully with a fixed user name.
type passingAuthenticator struct{ userName string }

func (p *passingAuthenticator) AuthenticateContext(_ context.Context) (*authenticator.Response, bool, error) {
	return &authenticator.Response{User: &user.DefaultInfo{Name: p.userName}}, true, nil
}

// exporterAttributesGetter returns attributes that identify a fixed Exporter object.
type exporterAttributesGetter struct{ namespace, name string }

func (e *exporterAttributesGetter) ContextAttributes(_ context.Context, u user.Info) (authorizer.Attributes, error) {
	return authorizer.AttributesRecord{
		User:      u,
		Namespace: e.namespace,
		Resource:  "Exporter",
		Name:      e.name,
	}, nil
}

// clientAttributesGetter returns attributes that identify a fixed Client object.
type clientAttributesGetter struct{ namespace, name string }

func (c *clientAttributesGetter) ContextAttributes(_ context.Context, u user.Info) (authorizer.Attributes, error) {
	return authorizer.AttributesRecord{
		User:      u,
		Namespace: c.namespace,
		Resource:  "Client",
		Name:      c.name,
	}, nil
}

// passingAuthorizer always allows.
type passingAuthorizer struct{}

func (passingAuthorizer) Authorize(_ context.Context, _ authorizer.Attributes) (authorizer.Decision, string, error) {
	return authorizer.DecisionAllow, "", nil
}

// authSuccessServiceCtx builds a ControllerService whose authentication always
// succeeds. A pre-populated Exporter object is stored in the fake client so
// that VerifyExporterObjectToken can fetch it.
func authSuccessServiceCtx(t *testing.T, cfg *config.Telemetry) (*ControllerService, context.Context) {
	t.Helper()

	scheme := k8sruntime.NewScheme()
	if err := jumpstarterdevv1alpha1.AddToScheme(scheme); err != nil {
		t.Fatalf("failed to add scheme: %v", err)
	}
	exporter := &jumpstarterdevv1alpha1.Exporter{
		ObjectMeta: metav1.ObjectMeta{Name: "test-exporter", Namespace: "default"},
	}
	fakeClient := fake.NewClientBuilder().WithScheme(scheme).WithObjects(exporter).Build()

	svc := &ControllerService{
		Client:          fakeClient,
		Authn:           &passingAuthenticator{userName: "test-user"},
		Authz:           passingAuthorizer{},
		Attr:            &exporterAttributesGetter{namespace: "default", name: "test-exporter"},
		TelemetryConfig: cfg,
	}
	return svc, context.Background()
}

// authSuccessClientServiceCtx is like authSuccessServiceCtx but authenticates as a Client.
func authSuccessClientServiceCtx(t *testing.T, cfg *config.Telemetry) (*ControllerService, context.Context) {
	t.Helper()

	scheme := k8sruntime.NewScheme()
	if err := jumpstarterdevv1alpha1.AddToScheme(scheme); err != nil {
		t.Fatalf("failed to add scheme: %v", err)
	}
	jclient := &jumpstarterdevv1alpha1.Client{
		ObjectMeta: metav1.ObjectMeta{Name: "test-client", Namespace: "default"},
	}
	fakeClient := fake.NewClientBuilder().WithScheme(scheme).WithObjects(jclient).Build()

	svc := &ControllerService{
		Client:          fakeClient,
		Authn:           &passingAuthenticator{userName: "test-user"},
		Authz:           passingAuthorizer{},
		Attr:            &clientAttributesGetter{namespace: "default", name: "test-client"},
		TelemetryConfig: cfg,
	}
	return svc, context.Background()
}

// authFailureServiceCtx builds a ControllerService whose authentication always
// fails, plus a context carrying a peer address, a captured logger, and the
// jlog.LogContext enrichment applied by the gRPC interceptors in production.
func authFailureServiceCtx(t *testing.T, peerAddr string) (*ControllerService, context.Context, *bytes.Buffer) {
	t.Helper()
	buf, ctx := withCapturedLog(t)
	ctx = grpcpeer.NewContext(ctx, &grpcpeer.Peer{
		Addr: fakeAddr{network: "tcp", addr: peerAddr},
	})
	ctx = jlog.LogContext(ctx)

	svc := &ControllerService{
		Authn: &failingAuthenticator{err: fmt.Errorf("token verification failed")},
		Authz: noopAuthorizer{},
		Attr:  noopAttributesGetter{},
	}
	return svc, ctx, buf
}

func TestControllerServiceRegister_AuthFailure_LogsWithPeer(t *testing.T) {
	svc, ctx, buf := authFailureServiceCtx(t, "203.0.113.7:33445")

	_, err := svc.Register(ctx, &pb.RegisterRequest{})
	if err == nil {
		t.Fatal("expected Register to fail authentication, but it succeeded")
	}

	logged := buf.String()
	if !strings.Contains(logged, "exporter authentication failed") {
		t.Errorf("expected 'exporter authentication failed' in log, got:\n%s", logged)
	}
	if !strings.Contains(logged, "203.0.113.7") {
		t.Errorf("expected peer IP in log, got:\n%s", logged)
	}
	if strings.Contains(logged, "33445") {
		t.Errorf("expected peer port to be stripped, got:\n%s", logged)
	}
	if n := strings.Count(logged, `"peer"`); n != 1 {
		t.Errorf(`expected exactly one "peer" key in log output, found %d:\n%s`, n, logged)
	}
}

func TestControllerServiceDial_AuthFailure_LogsWithPeer(t *testing.T) {
	svc, ctx, buf := authFailureServiceCtx(t, "198.51.100.23:44556")

	_, err := svc.Dial(ctx, &pb.DialRequest{})
	if err == nil {
		t.Fatal("expected Dial to fail authentication, but it succeeded")
	}

	logged := buf.String()
	if !strings.Contains(logged, "client authentication failed") {
		t.Errorf("expected 'client authentication failed' in log, got:\n%s", logged)
	}
	if !strings.Contains(logged, "198.51.100.23") {
		t.Errorf("expected peer IP in log, got:\n%s", logged)
	}
	if n := strings.Count(logged, `"peer"`); n != 1 {
		t.Errorf(`expected exactly one "peer" key in log output, found %d:\n%s`, n, logged)
	}
}

func TestDialRefusesAnEndedLease(t *testing.T) {
	scheme := k8sruntime.NewScheme()
	if err := jumpstarterdevv1alpha1.AddToScheme(scheme); err != nil {
		t.Fatalf("failed to add scheme: %v", err)
	}
	for _, tc := range []struct {
		name           string
		caller         string
		ended          bool
		exporterStatus string
		code           codes.Code
		message        string
	}{
		{"exporter serving the next lease", "owner", true,
			jumpstarterdevv1alpha1.ExporterStatusLeaseReady, codes.FailedPrecondition, "lease test-lease has ended"},
		{"exporter available again", "owner", true,
			jumpstarterdevv1alpha1.ExporterStatusAvailable, codes.FailedPrecondition, "lease test-lease has ended"},
		{"client the lease was shared with", "shared", true,
			jumpstarterdevv1alpha1.ExporterStatusLeaseReady, codes.FailedPrecondition, "lease test-lease has ended"},
		{"live lease, client without access", "shared", false,
			jumpstarterdevv1alpha1.ExporterStatusLeaseReady, codes.PermissionDenied, "permission denied"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			lease := &jumpstarterdevv1alpha1.Lease{
				ObjectMeta: metav1.ObjectMeta{Name: "test-lease", Namespace: "default"},
				Spec: jumpstarterdevv1alpha1.LeaseSpec{
					ClientRef:  corev1.LocalObjectReference{Name: "owner"},
					SharedWith: []string{"shared"},
				},
				Status: jumpstarterdevv1alpha1.LeaseStatus{
					ExporterRef: &corev1.LocalObjectReference{Name: "test-exporter"},
					Ended:       tc.ended,
				},
			}
			exporter := &jumpstarterdevv1alpha1.Exporter{
				ObjectMeta: metav1.ObjectMeta{Name: "test-exporter", Namespace: "default"},
				Status:     jumpstarterdevv1alpha1.ExporterStatus{ExporterStatusValue: tc.exporterStatus},
			}
			caller := &jumpstarterdevv1alpha1.Client{ObjectMeta: metav1.ObjectMeta{Name: tc.caller, Namespace: "default"}}
			svc := &ControllerService{
				Client: fake.NewClientBuilder().WithScheme(scheme).WithObjects(lease, exporter, caller).Build(),
				Authn:  &passingAuthenticator{userName: "test-user"},
				Authz:  passingAuthorizer{},
				Attr:   &clientAttributesGetter{namespace: "default", name: tc.caller},
			}
			// Dial waits up to 30s for an Available exporter
			ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
			defer cancel()

			_, err := svc.Dial(ctx, &pb.DialRequest{LeaseName: "test-lease"})

			if got := status.Convert(err); got.Code() != tc.code || got.Message() != tc.message {
				t.Fatalf("Dial = %v %q, want %v %q", got.Code(), got.Message(), tc.code, tc.message)
			}
		})
	}
}

// fakeStatusStream implements pb.ControllerService_StatusServer for driving
// the streaming Status RPC directly. Only Context() is exercised before the
// auth failure aborts the handler.
type fakeStatusStream struct {
	pb.ControllerService_StatusServer
	ctx context.Context
}

func (f *fakeStatusStream) Context() context.Context { return f.ctx }

func TestControllerServiceStatus_AuthFailure_LogsWithPeer(t *testing.T) {
	svc, ctx, buf := authFailureServiceCtx(t, "192.0.2.99:55667")

	err := svc.Status(&pb.StatusRequest{}, &fakeStatusStream{ctx: ctx})
	if err == nil {
		t.Fatal("expected Status to fail authentication, but it succeeded")
	}

	logged := buf.String()
	if !strings.Contains(logged, "exporter authentication failed") {
		t.Errorf("expected 'exporter authentication failed' in log, got:\n%s", logged)
	}
	if !strings.Contains(logged, "192.0.2.99") {
		t.Errorf("expected peer IP in log, got:\n%s", logged)
	}
	if n := strings.Count(logged, `"peer"`); n != 1 {
		t.Errorf(`expected exactly one "peer" key in log output, found %d:\n%s`, n, logged)
	}
}

// fakeServerStream implements grpc.ServerStream for testing wrappedStream.
type fakeServerStream struct {
	grpc.ServerStream
	ctx context.Context
}

func (f *fakeServerStream) Context() context.Context { return f.ctx }

// TestWrappedStreamContext_EnrichesPeer verifies the stream-interceptor
// wrapper enriches the stream context logger with the peer address, exactly
// like the unary interceptor does via jlog.LogContext.
func TestWrappedStreamContext_EnrichesPeer(t *testing.T) {
	buf, ctx := withCapturedLog(t)
	ctx = grpcpeer.NewContext(ctx, &grpcpeer.Peer{
		Addr: fakeAddr{network: "tcp", addr: "203.0.113.42:7777"},
	})

	ws := &wrappedStream{ServerStream: &fakeServerStream{ctx: ctx}}
	logf.FromContext(ws.Context()).Info("stream context test")

	logged := buf.String()
	if !strings.Contains(logged, "203.0.113.42") {
		t.Errorf("expected peer IP in log from wrapped stream context, got:\n%s", logged)
	}
	if strings.Contains(logged, "7777") {
		t.Errorf("expected peer port to be stripped, got:\n%s", logged)
	}
}

// fakeRouterStream implements pb.RouterService_StreamServer for driving the
// real RouterService.Stream method. Only Context() is exercised before the
// auth failure aborts the handler.
type fakeRouterStream struct {
	pb.RouterService_StreamServer
	ctx context.Context
}

func (f *fakeRouterStream) Context() context.Context { return f.ctx }

// TestRouterStream_AuthFailure_LogsWithPeer drives the real Stream method
// (not a replica of its logging sequence) with an invalid token and verifies
// the auth failure is logged with the peer address and without the token.
func TestRouterStream_AuthFailure_LogsWithPeer(t *testing.T) {
	const sensitiveToken = "header.payload.signature-secret-value"

	buf, baseCtx := withCapturedLog(t)
	md := metadata.Pairs("authorization", "Bearer "+sensitiveToken)
	ctx := metadata.NewIncomingContext(baseCtx, md)
	ctx = grpcpeer.NewContext(ctx, &grpcpeer.Peer{
		Addr: fakeAddr{network: "tcp", addr: "198.51.100.77:8888"},
	})

	svc := &RouterService{}
	err := svc.Stream(&fakeRouterStream{ctx: ctx})
	if err == nil {
		t.Fatal("expected Stream to fail authentication, but it succeeded")
	}

	st, ok := status.FromError(err)
	if !ok || st.Code() != codes.Unauthenticated {
		t.Errorf("expected codes.Unauthenticated, got %v", err)
	}

	logged := buf.String()
	if !strings.Contains(logged, "router authentication failed") {
		t.Errorf("expected 'router authentication failed' in log, got:\n%s", logged)
	}
	if !strings.Contains(logged, "198.51.100.77") {
		t.Errorf("expected peer IP in log, got:\n%s", logged)
	}
	if strings.Contains(logged, sensitiveToken) {
		t.Errorf("JWT token value was leaked in log output:\n%s", logged)
	}
	if n := strings.Count(logged, `"peer"`); n != 1 {
		t.Errorf(`expected exactly one "peer" key in log output, found %d:\n%s`, n, logged)
	}
}

// TestRouterAuthenticateValidToken covers the success path: a JWT signed with
// ROUTER_KEY and carrying the expected issuer/audience yields the subject.
func TestRouterAuthenticateValidToken(t *testing.T) {
	const routerKey = "test-router-key"
	t.Setenv("ROUTER_KEY", routerKey)

	exp := time.Now().Add(time.Hour).Truncate(time.Second)
	token := jwt.NewWithClaims(jwt.SigningMethodHS256, jwt.RegisteredClaims{
		Issuer:    "https://jumpstarter.dev/stream",
		Audience:  jwt.ClaimStrings{"https://jumpstarter.dev/router"},
		Subject:   "stream-e2e-unit",
		IssuedAt:  jwt.NewNumericDate(time.Now()),
		ExpiresAt: jwt.NewNumericDate(exp),
	})
	signed, err := token.SignedString([]byte(routerKey))
	if err != nil {
		t.Fatalf("failed to sign test token: %v", err)
	}

	md := metadata.Pairs("authorization", "Bearer "+signed)
	ctx := metadata.NewIncomingContext(context.Background(), md)

	svc := &RouterService{}
	subject, expiresAt, err := svc.authenticate(ctx)
	if err != nil {
		t.Fatalf("expected valid token to authenticate, got error: %v", err)
	}
	if subject != "stream-e2e-unit" {
		t.Errorf("expected subject 'stream-e2e-unit', got %q", subject)
	}
	if !expiresAt.Equal(exp) {
		t.Errorf("expected expiresAt %v, got %v", exp, expiresAt)
	}
}

func TestStatusResponseIncludesLeaseContext(t *testing.T) {
	const testLease = "test-lease"
	const testClient = "ci-client"

	t.Run("context from lease spec is included in StatusResponse", func(t *testing.T) {
		leaseContext := map[string]string{
			"build_id":     "nightly-42",
			"image_digest": "sha256:deadbeef",
		}

		leaseName := testLease
		clientName := testClient

		response := pb.StatusResponse{
			Leased:     true,
			LeaseName:  &leaseName,
			ClientName: &clientName,
			Context:    leaseContext,
		}

		if !response.Leased {
			t.Fatal("expected leased to be true")
		}
		if response.GetLeaseName() != testLease {
			t.Fatalf("expected lease_name %q, got %q", testLease, response.GetLeaseName())
		}
		if response.GetClientName() != testClient {
			t.Fatalf("expected client_name %q, got %q", testClient, response.GetClientName())
		}
		if len(response.Context) != 2 {
			t.Fatalf("expected 2 context entries, got %d", len(response.Context))
		}
		if response.Context["build_id"] != "nightly-42" {
			t.Fatalf("expected build_id 'nightly-42', got %q", response.Context["build_id"])
		}
		if response.Context["image_digest"] != "sha256:deadbeef" {
			t.Fatalf("expected image_digest 'sha256:deadbeef', got %q", response.Context["image_digest"])
		}
	})

	t.Run("nil context when lease has no context", func(t *testing.T) {
		leaseName := testLease
		clientName := testClient
		var leaseContext map[string]string

		response := pb.StatusResponse{
			Leased:     true,
			LeaseName:  &leaseName,
			ClientName: &clientName,
			Context:    leaseContext,
		}

		if len(response.Context) != 0 {
			t.Fatalf("expected empty context, got %d entries", len(response.Context))
		}
	})

	t.Run("no context when not leased", func(t *testing.T) {
		response := pb.StatusResponse{
			Leased: false,
		}

		if response.Context != nil {
			t.Fatalf("expected nil context when not leased, got %v", response.Context)
		}
	})
}

func newReleaseLeaseTestScheme(t *testing.T) *k8sruntime.Scheme {
	t.Helper()
	scheme := k8sruntime.NewScheme()
	if err := jumpstarterdevv1alpha1.AddToScheme(scheme); err != nil {
		t.Fatalf("failed to add scheme: %v", err)
	}
	return scheme
}

// TestIssue1205_Reproduction follows the exact reproduction steps from issue #1205:
// 1. Acquire a lease on a test exporter
// 2. Invoke ReleaseLease using the exporter's authenticated connection
// 3. Inspect controller logs
// 4. Verify attribution is present (was missing before the fix)
func TestIssue1205_Reproduction(t *testing.T) {
	scheme := newReleaseLeaseTestScheme(t)

	// Step 1: "Acquire a lease on a test exporter"
	lease := &jumpstarterdevv1alpha1.Lease{
		ObjectMeta: metav1.ObjectMeta{Name: "incident-lease-42", Namespace: "production"},
		Spec: jumpstarterdevv1alpha1.LeaseSpec{
			ClientRef: corev1.LocalObjectReference{Name: "ci-pipeline"},
			Selector:  metav1.LabelSelector{MatchLabels: map[string]string{"board": "rpi4"}},
			Release:   false,
		},
		Status: jumpstarterdevv1alpha1.LeaseStatus{
			ExporterRef: &corev1.LocalObjectReference{Name: "lab-exporter-7"},
			Ended:       false,
		},
	}
	exporter := &jumpstarterdevv1alpha1.Exporter{
		ObjectMeta: metav1.ObjectMeta{Name: "lab-exporter-7", Namespace: "production"},
	}
	svc := &ControllerService{
		Client: fake.NewClientBuilder().WithScheme(scheme).WithObjects(lease).Build(),
	}
	buf, ctx := withCapturedLog(t)

	// Step 2: "Invoke ReleaseLease using the exporter's authenticated connection"
	resp, err := svc.releaseLeaseAsExporter(ctx, exporter, &pb.ReleaseLeaseRequest{Name: "incident-lease-42"})
	if err != nil {
		t.Fatalf("ReleaseLease failed: %v", err)
	}
	if resp == nil {
		t.Fatal("expected non-nil response")
	}

	// Step 3: "Inspect controller logs"
	logged := buf.String()
	t.Logf("Controller log output:\n%s", logged)

	// Step 4: Verify attribution — before the fix, `logged` would be empty
	if logged == "" {
		t.Fatal("BUG NOT FIXED: no log output at all (the original issue)")
	}
	for _, want := range []string{
		`"lease": "incident-lease-42"`,
		`"namespace": "production"`,
		`"exporter": "lab-exporter-7"`,
		`"path": "ReleaseLease"`,
		`"outcome": "newly_marked"`,
	} {
		if !strings.Contains(logged, want) {
			t.Errorf("attribution field missing: expected %q in log", want)
		}
	}
}

func TestReleaseLeaseAsExporter_AttributionLogging(t *testing.T) {
	scheme := newReleaseLeaseTestScheme(t)
	exporter := &jumpstarterdevv1alpha1.Exporter{
		ObjectMeta: metav1.ObjectMeta{Name: "test-exporter", Namespace: "default"},
	}

	t.Run("newly marked logs ReleaseLease path and exporter", func(t *testing.T) {
		lease := &jumpstarterdevv1alpha1.Lease{
			ObjectMeta: metav1.ObjectMeta{Name: "lease-active", Namespace: "default"},
			Spec: jumpstarterdevv1alpha1.LeaseSpec{
				ClientRef: corev1.LocalObjectReference{Name: "test-client"},
				Selector:  metav1.LabelSelector{MatchLabels: map[string]string{"test": "true"}},
				Release:   false,
			},
			Status: jumpstarterdevv1alpha1.LeaseStatus{
				ExporterRef: &corev1.LocalObjectReference{Name: "test-exporter"},
				Ended:       false,
			},
		}
		svc := &ControllerService{
			Client: fake.NewClientBuilder().WithScheme(scheme).WithObjects(lease).Build(),
		}
		buf, ctx := withCapturedLog(t)

		resp, err := svc.releaseLeaseAsExporter(ctx, exporter, &pb.ReleaseLeaseRequest{Name: "lease-active"})
		if err != nil {
			t.Fatalf("unexpected error: %v", err)
		}
		if resp == nil {
			t.Fatal("expected response")
		}

		logged := buf.String()
		for _, want := range []string{
			"Lease marked for release by exporter",
			`"lease": "lease-active"`,
			`"namespace": "default"`,
			`"exporter": "test-exporter"`,
			`"path": "ReleaseLease"`,
			`"outcome": "newly_marked"`,
		} {
			if !strings.Contains(logged, want) {
				t.Errorf("expected %q in log, got:\n%s", want, logged)
			}
		}
		if strings.Contains(logged, `"outcome": "already_released"`) ||
			strings.Contains(logged, `"outcome": "already_ended"`) {
			t.Errorf("successful transition must not look like an idempotent retry, got:\n%s", logged)
		}
	})

	t.Run("idempotent already released is distinguishable", func(t *testing.T) {
		lease := &jumpstarterdevv1alpha1.Lease{
			ObjectMeta: metav1.ObjectMeta{Name: "lease-releasing", Namespace: "default"},
			Spec: jumpstarterdevv1alpha1.LeaseSpec{
				ClientRef: corev1.LocalObjectReference{Name: "test-client"},
				Selector:  metav1.LabelSelector{MatchLabels: map[string]string{"test": "true"}},
				Release:   true,
			},
			Status: jumpstarterdevv1alpha1.LeaseStatus{
				ExporterRef: &corev1.LocalObjectReference{Name: "test-exporter"},
				Ended:       false,
			},
		}
		svc := &ControllerService{
			Client: fake.NewClientBuilder().WithScheme(scheme).WithObjects(lease).Build(),
		}
		buf, ctx := withCapturedLog(t)

		_, err := svc.releaseLeaseAsExporter(ctx, exporter, &pb.ReleaseLeaseRequest{Name: "lease-releasing"})
		if err != nil {
			t.Fatalf("unexpected error: %v", err)
		}

		logged := buf.String()
		if !strings.Contains(logged, `"outcome": "already_released"`) {
			t.Errorf("expected already_released outcome, got:\n%s", logged)
		}
		if strings.Contains(logged, `"outcome": "newly_marked"`) {
			t.Errorf("idempotent retry must not emit newly_marked, got:\n%s", logged)
		}
	})

	t.Run("idempotent already ended is distinguishable", func(t *testing.T) {
		lease := &jumpstarterdevv1alpha1.Lease{
			ObjectMeta: metav1.ObjectMeta{Name: "lease-ended", Namespace: "default"},
			Spec: jumpstarterdevv1alpha1.LeaseSpec{
				ClientRef: corev1.LocalObjectReference{Name: "test-client"},
				Selector:  metav1.LabelSelector{MatchLabels: map[string]string{"test": "true"}},
				Release:   false,
			},
			Status: jumpstarterdevv1alpha1.LeaseStatus{
				ExporterRef: &corev1.LocalObjectReference{Name: "test-exporter"},
				Ended:       true,
			},
		}
		svc := &ControllerService{
			Client: fake.NewClientBuilder().WithScheme(scheme).WithObjects(lease).Build(),
		}
		buf, ctx := withCapturedLog(t)

		_, err := svc.releaseLeaseAsExporter(ctx, exporter, &pb.ReleaseLeaseRequest{Name: "lease-ended"})
		if err != nil {
			t.Fatalf("unexpected error: %v", err)
		}

		logged := buf.String()
		if !strings.Contains(logged, `"outcome": "already_ended"`) {
			t.Errorf("expected already_ended outcome, got:\n%s", logged)
		}
		if strings.Contains(logged, `"outcome": "newly_marked"`) {
			t.Errorf("idempotent retry must not emit newly_marked, got:\n%s", logged)
		}
	})

	t.Run("rejected request does not emit successful transition", func(t *testing.T) {
		lease := &jumpstarterdevv1alpha1.Lease{
			ObjectMeta: metav1.ObjectMeta{Name: "lease-other", Namespace: "default"},
			Spec: jumpstarterdevv1alpha1.LeaseSpec{
				ClientRef: corev1.LocalObjectReference{Name: "test-client"},
				Selector:  metav1.LabelSelector{MatchLabels: map[string]string{"test": "true"}},
				Release:   false,
			},
			Status: jumpstarterdevv1alpha1.LeaseStatus{
				ExporterRef: &corev1.LocalObjectReference{Name: "other-exporter"},
				Ended:       false,
			},
		}
		svc := &ControllerService{
			Client: fake.NewClientBuilder().WithScheme(scheme).WithObjects(lease).Build(),
		}
		buf, ctx := withCapturedLog(t)

		_, err := svc.releaseLeaseAsExporter(ctx, exporter, &pb.ReleaseLeaseRequest{Name: "lease-other"})
		if err == nil {
			t.Fatal("expected permission error")
		}

		logged := buf.String()
		if !strings.Contains(logged, `"outcome": "rejected"`) {
			t.Errorf("expected rejected outcome, got:\n%s", logged)
		}
		if strings.Contains(logged, `"outcome": "newly_marked"`) {
			t.Errorf("rejected request must not emit newly_marked, got:\n%s", logged)
		}
	})
}

func TestReleaseLeaseAsClient_AttributionLogging(t *testing.T) {
	scheme := newReleaseLeaseTestScheme(t)
	jclient := &jumpstarterdevv1alpha1.Client{
		ObjectMeta: metav1.ObjectMeta{Name: "test-client", Namespace: "default"},
	}

	t.Run("newly marked logs ReleaseLease path and client", func(t *testing.T) {
		lease := &jumpstarterdevv1alpha1.Lease{
			ObjectMeta: metav1.ObjectMeta{Name: "lease-owned", Namespace: "default"},
			Spec: jumpstarterdevv1alpha1.LeaseSpec{
				ClientRef: corev1.LocalObjectReference{Name: "test-client"},
				Selector:  metav1.LabelSelector{MatchLabels: map[string]string{"test": "true"}},
				Release:   false,
			},
		}
		svc := &ControllerService{
			Client: fake.NewClientBuilder().WithScheme(scheme).WithObjects(lease).Build(),
		}
		buf, ctx := withCapturedLog(t)

		resp, err := svc.releaseLeaseAsClient(ctx, jclient, &pb.ReleaseLeaseRequest{Name: "lease-owned"})
		if err != nil {
			t.Fatalf("unexpected error: %v", err)
		}
		if resp == nil {
			t.Fatal("expected response")
		}

		logged := buf.String()
		for _, want := range []string{
			"Lease marked for release by client",
			`"lease": "lease-owned"`,
			`"namespace": "default"`,
			`"client": "test-client"`,
			`"path": "ReleaseLease"`,
			`"outcome": "newly_marked"`,
		} {
			if !strings.Contains(logged, want) {
				t.Errorf("expected %q in log, got:\n%s", want, logged)
			}
		}
	})

	t.Run("idempotent already released is distinguishable", func(t *testing.T) {
		lease := &jumpstarterdevv1alpha1.Lease{
			ObjectMeta: metav1.ObjectMeta{Name: "lease-client-releasing", Namespace: "default"},
			Spec: jumpstarterdevv1alpha1.LeaseSpec{
				ClientRef: corev1.LocalObjectReference{Name: "test-client"},
				Selector:  metav1.LabelSelector{MatchLabels: map[string]string{"test": "true"}},
				Release:   true,
			},
		}
		svc := &ControllerService{
			Client: fake.NewClientBuilder().WithScheme(scheme).WithObjects(lease).Build(),
		}
		buf, ctx := withCapturedLog(t)

		_, err := svc.releaseLeaseAsClient(ctx, jclient, &pb.ReleaseLeaseRequest{Name: "lease-client-releasing"})
		if err != nil {
			t.Fatalf("unexpected error: %v", err)
		}

		logged := buf.String()
		if !strings.Contains(logged, `"outcome": "already_released"`) {
			t.Errorf("expected already_released outcome, got:\n%s", logged)
		}
		if strings.Contains(logged, `"outcome": "newly_marked"`) {
			t.Errorf("idempotent retry must not emit newly_marked, got:\n%s", logged)
		}
	})

	t.Run("idempotent already ended is distinguishable", func(t *testing.T) {
		lease := &jumpstarterdevv1alpha1.Lease{
			ObjectMeta: metav1.ObjectMeta{Name: "lease-client-ended", Namespace: "default"},
			Spec: jumpstarterdevv1alpha1.LeaseSpec{
				ClientRef: corev1.LocalObjectReference{Name: "test-client"},
				Selector:  metav1.LabelSelector{MatchLabels: map[string]string{"test": "true"}},
				Release:   false,
			},
			Status: jumpstarterdevv1alpha1.LeaseStatus{
				Ended: true,
			},
		}
		svc := &ControllerService{
			Client: fake.NewClientBuilder().WithScheme(scheme).WithObjects(lease).Build(),
		}
		buf, ctx := withCapturedLog(t)

		_, err := svc.releaseLeaseAsClient(ctx, jclient, &pb.ReleaseLeaseRequest{Name: "lease-client-ended"})
		if err != nil {
			t.Fatalf("unexpected error: %v", err)
		}

		logged := buf.String()
		if !strings.Contains(logged, `"outcome": "already_ended"`) {
			t.Errorf("expected already_ended outcome, got:\n%s", logged)
		}
		if strings.Contains(logged, `"outcome": "newly_marked"`) {
			t.Errorf("idempotent retry must not emit newly_marked, got:\n%s", logged)
		}
	})

	t.Run("rejected owner check does not emit successful transition", func(t *testing.T) {
		lease := &jumpstarterdevv1alpha1.Lease{
			ObjectMeta: metav1.ObjectMeta{Name: "lease-shared", Namespace: "default"},
			Spec: jumpstarterdevv1alpha1.LeaseSpec{
				ClientRef: corev1.LocalObjectReference{Name: "other-client"},
				Selector:  metav1.LabelSelector{MatchLabels: map[string]string{"test": "true"}},
				Release:   false,
			},
		}
		svc := &ControllerService{
			Client: fake.NewClientBuilder().WithScheme(scheme).WithObjects(lease).Build(),
		}
		buf, ctx := withCapturedLog(t)

		_, err := svc.releaseLeaseAsClient(ctx, jclient, &pb.ReleaseLeaseRequest{Name: "lease-shared"})
		if err == nil {
			t.Fatal("expected permission denied")
		}

		logged := buf.String()
		if !strings.Contains(logged, `"outcome": "rejected"`) {
			t.Errorf("expected rejected outcome, got:\n%s", logged)
		}
		if strings.Contains(logged, `"outcome": "newly_marked"`) {
			t.Errorf("rejected request must not emit newly_marked, got:\n%s", logged)
		}
	})
}

// leaseHooksService builds an authenticated ControllerService for the exporter
// "test-exporter" with the given status, backed by a fake client that also
// holds objs.
func leaseHooksService(
	t *testing.T, exporterStatus jumpstarterdevv1alpha1.ExporterStatus, objs ...client.Object,
) (*ControllerService, client.WithWatch) {
	t.Helper()
	scheme := k8sruntime.NewScheme()
	if err := jumpstarterdevv1alpha1.AddToScheme(scheme); err != nil {
		t.Fatalf("failed to add scheme: %v", err)
	}
	exporter := &jumpstarterdevv1alpha1.Exporter{
		ObjectMeta: metav1.ObjectMeta{Name: "test-exporter", Namespace: "default"},
		Status:     exporterStatus,
	}
	fakeClient := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(append(objs, exporter)...).
		WithStatusSubresource(&jumpstarterdevv1alpha1.Exporter{}).
		Build()
	svc := &ControllerService{
		Client: fakeClient,
		Authn:  &passingAuthenticator{userName: "test-user"},
		Authz:  passingAuthorizer{},
		Attr:   &exporterAttributesGetter{namespace: "default", name: "test-exporter"},
	}
	return svc, fakeClient
}

// exporterRPCContext carries the bearer token a real exporter sends, which
// Register and Status record after the fake authenticator accepts it.
func exporterRPCContext(parent context.Context) context.Context {
	return metadata.NewIncomingContext(parent, metadata.Pairs("authorization", "Bearer exporter-token"))
}

// TestUpdateLeaseHooks covers the transitions the controller accepts for an
// exporter's lease hook record. The record is what lets a restarted exporter
// resume a lease without repeating setup and still run owed cleanup, so it
// must refuse transitions that would let a stale or repeated hook run. Leases
// are identified by name and UID, since a name can be reused once the lease is
// deleted.
func TestUpdateLeaseHooks(t *testing.T) {
	leaseObj := func(name, uid string) *jumpstarterdevv1alpha1.Lease {
		return &jumpstarterdevv1alpha1.Lease{
			ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: "default", UID: types.UID(uid)},
			Spec:       jumpstarterdevv1alpha1.LeaseSpec{ClientRef: corev1.LocalObjectReference{Name: "client-" + uid}},
			Status:     jumpstarterdevv1alpha1.LeaseStatus{ExporterRef: &corev1.LocalObjectReference{Name: "test-exporter"}},
		}
	}
	a1, a2, b1 := leaseObj("a", "a-1"), leaseObj("a", "a-2"), leaseObj("b", "b-1")
	a1Ended := leaseObj("a", "a-1")
	a1Ended.Status.Ended = true
	hook := func(phase jumpstarterdevv1alpha1.LeaseHookPhase, attempts int32) *jumpstarterdevv1alpha1.LeaseHookStatus {
		return &jumpstarterdevv1alpha1.LeaseHookStatus{Phase: phase, Attempts: attempts}
	}
	record := func(lease *jumpstarterdevv1alpha1.Lease, before, after *jumpstarterdevv1alpha1.LeaseHookStatus) *jumpstarterdevv1alpha1.ExporterLeaseHooks {
		return &jumpstarterdevv1alpha1.ExporterLeaseHooks{
			LeaseRef: corev1.LocalObjectReference{Name: lease.Name}, LeaseUID: lease.UID,
			ClientName: lease.Spec.ClientRef.Name, BeforeLease: before, AfterLease: after,
		}
	}
	state := func(phase pb.LeaseHookPhase, attempts uint32) *pb.LeaseHookState {
		return &pb.LeaseHookState{Phase: phase, Attempts: attempts}
	}
	before := func(lease *jumpstarterdevv1alpha1.Lease, s *pb.LeaseHookState) *pb.UpdateLeaseHooksRequest {
		return &pb.UpdateLeaseHooksRequest{
			LeaseName: lease.Name, LeaseUid: string(lease.UID), Hook: &pb.UpdateLeaseHooksRequest_BeforeLease{BeforeLease: s},
		}
	}
	after := func(lease *jumpstarterdevv1alpha1.Lease, s *pb.LeaseHookState) *pb.UpdateLeaseHooksRequest {
		return &pb.UpdateLeaseHooksRequest{
			LeaseName: lease.Name, LeaseUid: string(lease.UID), Hook: &pb.UpdateLeaseHooksRequest_AfterLease{AfterLease: s},
		}
	}
	const (
		running   = jumpstarterdevv1alpha1.LeaseHookPhaseRunning
		succeeded = jumpstarterdevv1alpha1.LeaseHookPhaseSucceeded
		failed    = jumpstarterdevv1alpha1.LeaseHookPhaseFailed
		pRunning  = pb.LeaseHookPhase_LEASE_HOOK_PHASE_RUNNING
		pSuccess  = pb.LeaseHookPhase_LEASE_HOOK_PHASE_SUCCEEDED
	)

	cases := []struct {
		name     string
		assigned *jumpstarterdevv1alpha1.Lease // lease the exporter's leaseRef names
		deleted  bool                          // the assigned Lease object no longer exists
		initial  *jumpstarterdevv1alpha1.ExporterLeaseHooks
		req      *pb.UpdateLeaseHooksRequest
		wantCode codes.Code
		want     *jumpstarterdevv1alpha1.ExporterLeaseHooks // unchanged initial record on error
	}{
		{"setup of the assigned lease starts a record", a1, false, nil,
			before(a1, state(pRunning, 1)), codes.OK, record(a1, hook(running, 1), nil)},
		{"setup of a lease that is not assigned is refused", b1, false, nil,
			before(a1, state(pRunning, 1)), codes.FailedPrecondition, nil},
		{"a new lease replaces the previous record", b1, false, record(a1, hook(succeeded, 1), hook(running, 1)),
			before(b1, state(pRunning, 1)), codes.OK, record(b1, hook(running, 1), nil)},
		{"a new lease reusing a finished lease's name starts a fresh record", a2, false,
			record(a1, hook(succeeded, 1), hook(succeeded, 1)),
			before(a2, state(pRunning, 1)), codes.OK, record(a2, hook(running, 1), nil)},
		{"a hook cannot finish before it starts", a1, false, nil,
			before(a1, state(pSuccess, 1)), codes.FailedPrecondition, nil},
		{"a failed hook records its failure action and message", a1, false, record(a1, hook(running, 1), nil),
			before(a1, &pb.LeaseHookState{
				Phase:     pb.LeaseHookPhase_LEASE_HOOK_PHASE_FAILED,
				OnFailure: pb.LeaseHookFailureAction_LEASE_HOOK_FAILURE_ACTION_END_LEASE,
				Message:   "exit code 3", Attempts: 1,
			}), codes.OK,
			record(a1, &jumpstarterdevv1alpha1.LeaseHookStatus{
				Phase: failed, OnFailure: "endLease", Message: "exit code 3", Attempts: 1,
			}, nil)},
		{"a retried call is accepted unchanged", a1, false, record(a1, hook(running, 1), nil),
			before(a1, state(pRunning, 1)), codes.OK, record(a1, hook(running, 1), nil)},
		{"a hook cut off by a restart is re-run as the next attempt", a1, false, record(a1, hook(running, 1), nil),
			before(a1, state(pRunning, 2)), codes.OK, record(a1, hook(running, 2), nil)},
		{"setup that finishes after its lease ended is recorded", nil, false, record(a1, hook(running, 1), nil),
			before(a1, state(pSuccess, 1)), codes.OK, record(a1, hook(succeeded, 1), nil)},
		{"setup is not re-run once its lease ended", nil, false, record(a1, hook(running, 1), nil),
			before(a1, state(pRunning, 2)), codes.FailedPrecondition, record(a1, hook(running, 1), nil)},
		{"an old setup outcome cannot finish a newer running attempt", a1, false, record(a1, hook(running, 2), nil),
			before(a1, state(pSuccess, 1)), codes.FailedPrecondition, record(a1, hook(running, 2), nil)},
		{"an old cleanup outcome cannot finish a newer running attempt", a1, false,
			record(a1, hook(succeeded, 1), hook(running, 2)),
			after(a1, state(pSuccess, 1)), codes.FailedPrecondition, record(a1, hook(succeeded, 1), hook(running, 2))},
		{"a retried outcome is accepted unchanged", a1, false, record(a1, hook(succeeded, 2), nil),
			before(a1, state(pSuccess, 2)), codes.OK, record(a1, hook(succeeded, 2), nil)},
		{"a finished hook is not run again", a1, false, record(a1, hook(succeeded, 1), nil),
			before(a1, state(pRunning, 2)), codes.FailedPrecondition, record(a1, hook(succeeded, 1), nil)},
		{"setup cannot start again once cleanup has", a1, false, record(a1, hook(running, 1), hook(running, 1)),
			before(a1, state(pRunning, 2)), codes.FailedPrecondition, record(a1, hook(running, 1), hook(running, 1))},
		{"cleanup runs after the lease ended", nil, false, record(a1, hook(succeeded, 1), nil),
			after(a1, state(pRunning, 1)), codes.OK, record(a1, hook(succeeded, 1), hook(running, 1))},
		{"cleanup runs once the assigned lease is deleted", a1, true, record(a1, hook(succeeded, 1), nil),
			after(a1, state(pRunning, 1)), codes.OK, record(a1, hook(succeeded, 1), hook(running, 1))},
		{"cleanup waits for setup to finish", nil, false, record(a1, hook(running, 1), nil),
			after(a1, state(pRunning, 1)), codes.FailedPrecondition, record(a1, hook(running, 1), nil)},
		{"setup of an ended lease is refused while it is still referenced", a1Ended, false, nil,
			before(a1, state(pRunning, 1)), codes.FailedPrecondition, nil},
		{"cleanup of an ended lease is recorded while it is still referenced", a1Ended, false,
			record(a1, hook(succeeded, 1), nil),
			after(a1, state(pRunning, 1)), codes.OK, record(a1, hook(succeeded, 1), hook(running, 1))},
		{"cleanup of an old lease is refused once another lease is assigned", b1, false, record(a1, hook(succeeded, 1), nil),
			after(a1, state(pRunning, 1)), codes.FailedPrecondition, record(a1, hook(succeeded, 1), nil)},
		{"cleanup of an old lease is refused once a lease with its name is assigned", a2, false,
			record(a1, hook(succeeded, 1), nil),
			after(a1, state(pRunning, 1)), codes.FailedPrecondition, record(a1, hook(succeeded, 1), nil)},
		{"cleanup without a record is refused", nil, false, nil,
			after(a1, state(pRunning, 1)), codes.FailedPrecondition, nil},
		{"a long failure message is cut short, keeping whole characters", a1, false, record(a1, hook(running, 1), nil),
			before(a1, &pb.LeaseHookState{
				Phase: pb.LeaseHookPhase_LEASE_HOOK_PHASE_FAILED, Attempts: 1, Message: "x" + strings.Repeat("é", 1000),
			}), codes.OK,
			record(a1, &jumpstarterdevv1alpha1.LeaseHookStatus{
				Phase: failed, Attempts: 1, Message: "x" + strings.Repeat("é", 511), // 1023 bytes: the next é would not fit
			}, nil)},
		{"attempts beyond the CRD's range are capped", a1, false, nil,
			before(a1, state(pRunning, math.MaxUint32)), codes.OK, record(a1, hook(running, math.MaxInt32), nil)},
		{"an unspecified phase is invalid", a1, false, nil,
			before(a1, state(pb.LeaseHookPhase_LEASE_HOOK_PHASE_UNSPECIFIED, 1)), codes.InvalidArgument, nil},
		{"the lease UID is required", a1, false, nil,
			before(leaseObj("a", ""), state(pRunning, 1)), codes.InvalidArgument, nil},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			var leaseRef *corev1.LocalObjectReference
			var objs []client.Object
			if tc.assigned != nil {
				leaseRef = &corev1.LocalObjectReference{Name: tc.assigned.Name}
				if !tc.deleted {
					objs = append(objs, tc.assigned.DeepCopy())
				}
			}
			svc, c := leaseHooksService(t, jumpstarterdevv1alpha1.ExporterStatus{
				LeaseRef: leaseRef, LeaseHooks: tc.initial,
			}, objs...)
			resp, err := svc.UpdateLeaseHooks(context.Background(), tc.req)
			if got := status.Code(err); got != tc.wantCode {
				t.Fatalf("UpdateLeaseHooks code = %v (%v), want %v", got, err, tc.wantCode)
			}

			var exporter jumpstarterdevv1alpha1.Exporter
			key := types.NamespacedName{Namespace: "default", Name: "test-exporter"}
			if err := c.Get(context.Background(), key, &exporter); err != nil {
				t.Fatalf("failed to get exporter: %v", err)
			}
			got := exporter.Status.LeaseHooks
			if diff := leaseHooksDiff(got, tc.want); diff != "" {
				t.Fatalf("leaseHooks: %s", diff)
			}
			if tc.wantCode == codes.OK &&
				(resp.GetLeaseName() != got.LeaseRef.Name || resp.GetLeaseUid() != string(got.LeaseUID)) {
				t.Fatalf("response lease = %q/%q, want the stored record's %q/%q",
					resp.GetLeaseName(), resp.GetLeaseUid(), got.LeaseRef.Name, got.LeaseUID)
			}
		})
	}
}

// An update the API server rejects as invalid cannot succeed on retry, so the
// exporter must not keep retrying it: report it as InvalidArgument.
func TestUpdateLeaseHooksReportsInvalidUpdate(t *testing.T) {
	scheme := k8sruntime.NewScheme()
	if err := jumpstarterdevv1alpha1.AddToScheme(scheme); err != nil {
		t.Fatalf("failed to add scheme: %v", err)
	}
	lease := &jumpstarterdevv1alpha1.Lease{
		ObjectMeta: metav1.ObjectMeta{Name: "a", Namespace: "default", UID: "a-1"},
		Status:     jumpstarterdevv1alpha1.LeaseStatus{ExporterRef: &corev1.LocalObjectReference{Name: "test-exporter"}},
	}
	exporter := &jumpstarterdevv1alpha1.Exporter{
		ObjectMeta: metav1.ObjectMeta{Name: "test-exporter", Namespace: "default"},
		Status:     jumpstarterdevv1alpha1.ExporterStatus{LeaseRef: &corev1.LocalObjectReference{Name: "a"}},
	}
	fakeClient := fake.NewClientBuilder().
		WithScheme(scheme).
		WithObjects(lease, exporter).
		WithStatusSubresource(&jumpstarterdevv1alpha1.Exporter{}).
		WithInterceptorFuncs(interceptor.Funcs{
			SubResourcePatch: func(_ context.Context, _ client.Client, _ string, obj client.Object, _ client.Patch,
				_ ...client.SubResourcePatchOption) error {
				return apierrors.NewInvalid(schema.GroupKind{Group: "jumpstarter.dev", Kind: "Exporter"},
					obj.GetName(), field.ErrorList{field.Invalid(field.NewPath("status"), nil, "rejected")})
			},
		}).
		Build()
	svc := &ControllerService{
		Client: fakeClient,
		Authn:  &passingAuthenticator{userName: "test-user"},
		Authz:  passingAuthorizer{},
		Attr:   &exporterAttributesGetter{namespace: "default", name: "test-exporter"},
	}

	_, err := svc.UpdateLeaseHooks(context.Background(), &pb.UpdateLeaseHooksRequest{
		LeaseName: "a", LeaseUid: "a-1",
		Hook: &pb.UpdateLeaseHooksRequest_BeforeLease{BeforeLease: &pb.LeaseHookState{
			Phase: pb.LeaseHookPhase_LEASE_HOOK_PHASE_RUNNING, Attempts: 1,
		}},
	})
	if got := status.Code(err); got != codes.InvalidArgument {
		t.Fatalf("UpdateLeaseHooks code = %v (%v), want InvalidArgument", got, err)
	}
}

// Status reports are asynchronous: one the exporter sent before it started a
// lease's record can arrive after it. Such a late Available must leave the
// record, and the registration that says the exporter keeps it, in place, so
// the controller still holds the exporter while it owes cleanup. A restarted
// exporter registering again keeps both; one registering without the flag (an
// exporter rolled back to an older version) drops them.
func TestLateAvailableReportKeepsLeaseHookHold(t *testing.T) {
	lease := &jumpstarterdevv1alpha1.Lease{
		ObjectMeta: metav1.ObjectMeta{Name: "a", Namespace: "default", UID: "a-1"},
		Status:     jumpstarterdevv1alpha1.LeaseStatus{ExporterRef: &corev1.LocalObjectReference{Name: "test-exporter"}},
	}
	svc, c := leaseHooksService(t, jumpstarterdevv1alpha1.ExporterStatus{
		LeaseRef: &corev1.LocalObjectReference{Name: "a"},
	}, lease)
	ctx := exporterRPCContext(context.Background())
	exporterStatus := func() jumpstarterdevv1alpha1.ExporterStatus {
		t.Helper()
		var exporter jumpstarterdevv1alpha1.Exporter
		if err := c.Get(ctx, types.NamespacedName{Namespace: "default", Name: "test-exporter"}, &exporter); err != nil {
			t.Fatalf("failed to get exporter: %v", err)
		}
		return exporter.Status
	}

	if _, err := svc.Register(ctx, &pb.RegisterRequest{RecordsLeaseHooks: true}); err != nil {
		t.Fatalf("Register: %v", err)
	}
	if _, err := svc.UpdateLeaseHooks(ctx, &pb.UpdateLeaseHooksRequest{
		LeaseName: "a", LeaseUid: "a-1",
		Hook: &pb.UpdateLeaseHooksRequest_BeforeLease{BeforeLease: &pb.LeaseHookState{
			Phase: pb.LeaseHookPhase_LEASE_HOOK_PHASE_RUNNING, Attempts: 1,
		}},
	}); err != nil {
		t.Fatalf("UpdateLeaseHooks: %v", err)
	}
	if _, err := svc.ReportStatus(ctx, &pb.ReportStatusRequest{Status: pb.ExporterStatus_EXPORTER_STATUS_AVAILABLE}); err != nil {
		t.Fatalf("ReportStatus: %v", err)
	}
	if st := exporterStatus(); !st.RecordsLeaseHooks || !st.LeaseHooks.OwesAfterLease() {
		t.Fatalf("after a late Available: recordsLeaseHooks=%v owesAfterLease=%v, want both true",
			st.RecordsLeaseHooks, st.LeaseHooks.OwesAfterLease())
	}

	if _, err := svc.Register(ctx, &pb.RegisterRequest{RecordsLeaseHooks: true}); err != nil {
		t.Fatalf("Register: %v", err)
	}
	if st := exporterStatus(); !st.RecordsLeaseHooks || !st.LeaseHooks.OwesAfterLease() {
		t.Fatalf("after a restart: recordsLeaseHooks=%v owesAfterLease=%v, want both true",
			st.RecordsLeaseHooks, st.LeaseHooks.OwesAfterLease())
	}

	if _, err := svc.Register(ctx, &pb.RegisterRequest{}); err != nil {
		t.Fatalf("Register: %v", err)
	}
	if st := exporterStatus(); st.RecordsLeaseHooks || st.LeaseHooks != nil {
		t.Fatalf("after registering without the flag: recordsLeaseHooks=%v leaseHooks=%+v, want unset",
			st.RecordsLeaseHooks, st.LeaseHooks)
	}
}

// fencedReport is a status report of session epoch, numbered sequence.
func fencedReport(epoch, sequence int64, st pb.ExporterStatus) *pb.ReportStatusRequest {
	return &pb.ReportStatusRequest{SessionEpoch: epoch, Sequence: sequence, Status: st}
}

// TestReportStatusOrdering covers the order in which the controller applies
// the status reports of an exporter. Reports go through a retrying path, so one
// can arrive after a newer one, or twice; the newest report must stay applied.
func TestReportStatusOrdering(t *testing.T) {
	const (
		available  = pb.ExporterStatus_EXPORTER_STATUS_AVAILABLE
		leaseReady = pb.ExporterStatus_EXPORTER_STATUS_LEASE_READY
	)
	stored := func(epoch, sequence int64, value string) jumpstarterdevv1alpha1.ExporterStatus {
		return jumpstarterdevv1alpha1.ExporterStatus{
			Session: &jumpstarterdevv1alpha1.ExporterSession{
				Epoch: epoch, State: jumpstarterdevv1alpha1.ExporterSessionOpen, ReportSequence: sequence,
			},
			ExporterStatusValue: value,
		}
	}
	cases := []struct {
		name      string
		stored    jumpstarterdevv1alpha1.ExporterStatus
		req       *pb.ReportStatusRequest
		wantCode  codes.Code
		wantValue string
		wantSeq   int64
		wantWrite bool
	}{
		{"a newer report is applied and its number kept",
			stored(2, 3, "Available"), fencedReport(2, 4, leaseReady), codes.OK, "LeaseReady", 4, true},
		{"a report older than the last one applied is refused",
			stored(2, 4, "Available"), fencedReport(2, 3, leaseReady), codes.FailedPrecondition, "Available", 4, false},
		{"a retry of the last report applied is accepted without a second write",
			stored(2, 4, "Available"), fencedReport(2, 4, available), codes.OK, "Available", 4, false},
		{"a report of a session a later registration replaced is refused",
			stored(3, 0, "Available"), fencedReport(2, 9, leaseReady), codes.FailedPrecondition, "Available", 0, false},
		{"a report without an epoch, from a released exporter, is applied and keeps the number",
			stored(2, 4, "LeaseReady"), &pb.ReportStatusRequest{Status: available}, codes.OK, "Available", 4, true},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			svc, c := leaseHooksService(t, tc.stored)
			ctx := context.Background()
			key := types.NamespacedName{Namespace: "default", Name: "test-exporter"}
			var before, after jumpstarterdevv1alpha1.Exporter
			if err := c.Get(ctx, key, &before); err != nil {
				t.Fatal(err)
			}
			_, err := svc.ReportStatus(ctx, tc.req)
			if got := status.Code(err); got != tc.wantCode {
				t.Fatalf("ReportStatus code = %v (%v), want %v", got, err, tc.wantCode)
			}
			if err := c.Get(ctx, key, &after); err != nil {
				t.Fatal(err)
			}
			if after.Status.ExporterStatusValue != tc.wantValue || after.Status.Session.ReportSequence != tc.wantSeq {
				t.Fatalf("stored status %q, report %d; want %q, report %d",
					after.Status.ExporterStatusValue, after.Status.Session.ReportSequence, tc.wantValue, tc.wantSeq)
			}
			if wrote := after.ResourceVersion != before.ResourceVersion; wrote != tc.wantWrite {
				t.Fatalf("exporter written = %v, want %v", wrote, tc.wantWrite)
			}
		})
	}
}

// TestReplacedExporterProcessIsFenced follows two processes of one exporter: a
// restarted exporter whose old process still has messages in flight, or a
// second process started with the same credentials. Once the second has
// registered, nothing the first sends may change the exporter's state.
func TestReplacedExporterProcessIsFenced(t *testing.T) {
	svc, c := leaseHooksService(t, jumpstarterdevv1alpha1.ExporterStatus{})
	ctx := exporterRPCContext(context.Background())
	stored := func() jumpstarterdevv1alpha1.ExporterStatus {
		t.Helper()
		var exporter jumpstarterdevv1alpha1.Exporter
		if err := c.Get(ctx, types.NamespacedName{Namespace: "default", Name: "test-exporter"}, &exporter); err != nil {
			t.Fatal(err)
		}
		return exporter.Status
	}
	const (
		available  = pb.ExporterStatus_EXPORTER_STATUS_AVAILABLE
		leaseReady = pb.ExporterStatus_EXPORTER_STATUS_LEASE_READY
	)

	first, err := svc.Register(ctx, &pb.RegisterRequest{})
	if err != nil {
		t.Fatal(err)
	}
	if _, err := svc.ReportStatus(ctx, fencedReport(first.SessionEpoch, 1, leaseReady)); err != nil {
		t.Fatal(err)
	}
	second, err := svc.Register(ctx, &pb.RegisterRequest{})
	if err != nil {
		t.Fatal(err)
	}
	if second.SessionEpoch <= first.SessionEpoch {
		t.Fatalf("second registration got epoch %d, first %d", second.SessionEpoch, first.SessionEpoch)
	}
	// The new process numbers its reports from 1 again.
	if _, err := svc.ReportStatus(ctx, fencedReport(second.SessionEpoch, 1, available)); err != nil {
		t.Fatal(err)
	}
	if got := stored().ExporterStatusValue; got != "Available" {
		t.Fatalf("first report of the new process: stored %q, want Available", got)
	}

	if _, err := svc.ReportStatus(ctx, fencedReport(first.SessionEpoch, 2, leaseReady)); status.Code(err) != codes.FailedPrecondition {
		t.Fatalf("report of the replaced process: got %v, want FailedPrecondition", err)
	}
	if _, err := svc.Unregister(ctx, &pb.UnregisterRequest{SessionEpoch: first.SessionEpoch}); status.Code(err) != codes.FailedPrecondition {
		t.Fatalf("Unregister of the replaced process: got %v, want FailedPrecondition", err)
	}
	if got := stored().ExporterStatusValue; got != "Available" {
		t.Fatalf("after the replaced process reported and unregistered: stored %q, want Available", got)
	}

	if _, err := svc.Unregister(ctx, &pb.UnregisterRequest{SessionEpoch: second.SessionEpoch}); err != nil {
		t.Fatal(err)
	}
	if got := stored().ExporterStatusValue; got != "Offline" {
		t.Fatalf("after the current process unregistered: stored %q, want Offline", got)
	}
}

// TestUnregisterEndsTheSession follows an exporter process through shutdown.
// Its drain task can have a report in flight when it unregisters, and a report
// whose write failed can be retried; either may reach the controller after the
// Unregister, numbered above the last report applied. Once the process has
// unregistered, nothing it sends may bring the exporter back.
func TestUnregisterEndsTheSession(t *testing.T) {
	svc, c := leaseHooksService(t, jumpstarterdevv1alpha1.ExporterStatus{})
	ctx := exporterRPCContext(context.Background())
	stored := func() jumpstarterdevv1alpha1.Exporter {
		t.Helper()
		var exporter jumpstarterdevv1alpha1.Exporter
		if err := c.Get(ctx, types.NamespacedName{Namespace: "default", Name: "test-exporter"}, &exporter); err != nil {
			t.Fatal(err)
		}
		return exporter
	}
	const available = pb.ExporterStatus_EXPORTER_STATUS_AVAILABLE

	registration, err := svc.Register(ctx, &pb.RegisterRequest{})
	if err != nil {
		t.Fatal(err)
	}
	epoch := registration.SessionEpoch
	if _, err := svc.ReportStatus(ctx, fencedReport(epoch, 4, available)); err != nil {
		t.Fatal(err)
	}
	if _, err := svc.Unregister(ctx, &pb.UnregisterRequest{SessionEpoch: epoch}); err != nil {
		t.Fatal(err)
	}

	if _, err := svc.ReportStatus(ctx, fencedReport(epoch, 5, available)); status.Code(err) != codes.FailedPrecondition {
		t.Fatalf("report 5 after the Unregister: got %v, want FailedPrecondition", err)
	}
	if got := stored().Status.ExporterStatusValue; got != "Offline" {
		t.Fatalf("after a late report of the unregistered process: stored %q, want Offline", got)
	}

	// The process sends Unregister again when it got no answer to the first.
	before := stored().ResourceVersion
	if _, err := svc.Unregister(ctx, &pb.UnregisterRequest{SessionEpoch: epoch}); err != nil {
		t.Fatalf("Unregister again: %v", err)
	}
	if after := stored().ResourceVersion; after != before {
		t.Fatalf("Unregister again wrote the exporter (resourceVersion %s -> %s)", before, after)
	}

	next, err := svc.Register(ctx, &pb.RegisterRequest{})
	if err != nil {
		t.Fatal(err)
	}
	if next.SessionEpoch != epoch+1 {
		t.Fatalf("registration after the Unregister got epoch %d, want %d", next.SessionEpoch, epoch+1)
	}
	if _, err := svc.ReportStatus(ctx, fencedReport(next.SessionEpoch, 1, available)); err != nil {
		t.Fatalf("first report of the next process: %v", err)
	}
	if got := stored().Status.ExporterStatusValue; got != "Available" {
		t.Fatalf("after the next process reported: stored %q, want Available", got)
	}
	if _, err := svc.Unregister(ctx, &pb.UnregisterRequest{SessionEpoch: epoch}); status.Code(err) != codes.FailedPrecondition {
		t.Fatalf("Unregister of the ended session after a new registration: got %v, want FailedPrecondition", err)
	}
	if got := stored().Status.ExporterStatusValue; got != "Available" {
		t.Fatalf("after the old session's Unregister: stored %q, want Available", got)
	}
}

// A status write that keeps conflicting outlasts patchExporterStatus's retries.
// The request is still valid, so the exporter must be told to send it again:
// UNAVAILABLE, which every exporter version retries, not INTERNAL, which
// released exporters drop, leaving the exporter's record wrong. Sent again
// once the writes stop conflicting, it is applied.
func TestExhaustedConflictAsksForTheRequestAgain(t *testing.T) {
	cases := []struct {
		name string
		send func(*ControllerService) error
		want string
	}{
		{"ReportStatus", func(svc *ControllerService) error {
			_, err := svc.ReportStatus(context.Background(), fencedReport(1, 1, pb.ExporterStatus_EXPORTER_STATUS_AVAILABLE))
			return err
		}, "Available"},
		{"Unregister", func(svc *ControllerService) error {
			_, err := svc.Unregister(context.Background(), &pb.UnregisterRequest{SessionEpoch: 1})
			return err
		}, "Offline"},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			scheme := k8sruntime.NewScheme()
			if err := jumpstarterdevv1alpha1.AddToScheme(scheme); err != nil {
				t.Fatalf("failed to add scheme: %v", err)
			}
			exporter := &jumpstarterdevv1alpha1.Exporter{
				ObjectMeta: metav1.ObjectMeta{Name: "test-exporter", Namespace: "default"},
				Status: jumpstarterdevv1alpha1.ExporterStatus{
					Session:             &jumpstarterdevv1alpha1.ExporterSession{Epoch: 1, State: jumpstarterdevv1alpha1.ExporterSessionOpen},
					ExporterStatusValue: "LeaseReady",
				},
			}
			conflicting := true
			c := fake.NewClientBuilder().
				WithScheme(scheme).
				WithObjects(exporter).
				WithStatusSubresource(&jumpstarterdevv1alpha1.Exporter{}).
				WithInterceptorFuncs(interceptor.Funcs{
					SubResourcePatch: func(ctx context.Context, c client.Client, subResource string, obj client.Object,
						patch client.Patch, opts ...client.SubResourcePatchOption) error {
						if conflicting {
							return apierrors.NewConflict(schema.GroupResource{Group: "jumpstarter.dev", Resource: "exporters"},
								obj.GetName(), fmt.Errorf("the object has been modified"))
						}
						return c.SubResource(subResource).Patch(ctx, obj, patch, opts...)
					},
				}).
				Build()
			svc := &ControllerService{
				Client: c,
				Authn:  &passingAuthenticator{userName: "test-user"},
				Authz:  passingAuthorizer{},
				Attr:   &exporterAttributesGetter{namespace: "default", name: "test-exporter"},
			}
			storedValue := func() string {
				t.Helper()
				var current jumpstarterdevv1alpha1.Exporter
				if err := c.Get(context.Background(), client.ObjectKeyFromObject(exporter), &current); err != nil {
					t.Fatal(err)
				}
				return current.Status.ExporterStatusValue
			}

			if err := tc.send(svc); status.Code(err) != codes.Unavailable {
				t.Fatalf("while every write conflicts: got %v, want Unavailable", err)
			}
			if got := storedValue(); got != "LeaseReady" {
				t.Fatalf("after the conflicting writes: stored %q, want LeaseReady", got)
			}

			conflicting = false
			if err := tc.send(svc); err != nil {
				t.Fatalf("sent again: %v", err)
			}
			if got := storedValue(); got != tc.want {
				t.Fatalf("after it was sent again: stored %q, want %s", got, tc.want)
			}
		})
	}
}

// leaseHooksDiff compares records, ignoring transition times.
func leaseHooksDiff(got, want *jumpstarterdevv1alpha1.ExporterLeaseHooks) string {
	if got == nil || want == nil {
		if got != want {
			return fmt.Sprintf("got %+v, want %+v", got, want)
		}
		return ""
	}
	if got.LeaseRef.Name != want.LeaseRef.Name || got.LeaseUID != want.LeaseUID || got.ClientName != want.ClientName {
		return fmt.Sprintf("lease %q/%q of %q, want %q/%q of %q", got.LeaseRef.Name, got.LeaseUID, got.ClientName,
			want.LeaseRef.Name, want.LeaseUID, want.ClientName)
	}
	hookDiff := func(name string, g, w *jumpstarterdevv1alpha1.LeaseHookStatus) string {
		if g == nil || w == nil {
			if g != w {
				return fmt.Sprintf("%s %+v, want %+v", name, g, w)
			}
			return ""
		}
		if g.Phase != w.Phase || g.Attempts != w.Attempts || g.OnFailure != w.OnFailure || g.Message != w.Message {
			return fmt.Sprintf("%s %+v, want %+v", name, *g, *w)
		}
		return ""
	}
	return hookDiff("beforeLease", got.BeforeLease, want.BeforeLease) + hookDiff("afterLease", got.AfterLease, want.AfterLease)
}

// capturingStatusStream records what the Status RPC sends to the exporter.
type capturingStatusStream struct {
	pb.ControllerService_StatusServer
	ctx  context.Context
	sent chan *pb.StatusResponse
}

func (s *capturingStatusStream) Context() context.Context { return s.ctx }

func (s *capturingStatusStream) Send(r *pb.StatusResponse) error {
	s.sent <- r
	return nil
}

// Exporters detect a controller that keeps lease hook records by the presence
// of lease_hooks, so it must be set even when there is no record.
func TestStatusStreamSendsLeaseHooks(t *testing.T) {
	cases := []struct {
		name      string
		recorded  *jumpstarterdevv1alpha1.ExporterLeaseHooks
		wantLease string
	}{
		{"recorded", &jumpstarterdevv1alpha1.ExporterLeaseHooks{
			LeaseRef: corev1.LocalObjectReference{Name: "a"}, LeaseUID: "a-1", ClientName: "recorded-client",
			BeforeLease: &jumpstarterdevv1alpha1.LeaseHookStatus{
				Phase: jumpstarterdevv1alpha1.LeaseHookPhaseSucceeded, Attempts: 1,
			},
		}, "a"},
		{"none", nil, ""},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			lease := &jumpstarterdevv1alpha1.Lease{
				ObjectMeta: metav1.ObjectMeta{Name: "a", Namespace: "default", UID: "a-1"},
				Spec:       jumpstarterdevv1alpha1.LeaseSpec{ClientRef: corev1.LocalObjectReference{Name: "client"}},
				Status:     jumpstarterdevv1alpha1.LeaseStatus{ExporterRef: &corev1.LocalObjectReference{Name: "test-exporter"}},
			}
			svc, c := leaseHooksService(t, jumpstarterdevv1alpha1.ExporterStatus{
				LeaseRef: &corev1.LocalObjectReference{Name: "a"}, LeaseHooks: tc.recorded,
			}, lease)
			streamExporters(t, svc, c)

			ctx, cancel := context.WithCancel(exporterRPCContext(context.Background()))
			defer cancel()
			stream := &capturingStatusStream{ctx: ctx, sent: make(chan *pb.StatusResponse, 1)}
			done := make(chan error, 1)
			go func() { done <- svc.Status(&pb.StatusRequest{}, stream) }()

			select {
			case resp := <-stream.sent:
				if resp.LeaseHooks == nil {
					t.Fatal("lease_hooks not set")
				}
				if got := resp.GetLeaseHooks().GetLeaseName(); got != tc.wantLease {
					t.Fatalf("lease_hooks lease = %q, want %q", got, tc.wantLease)
				}
				// The exporter tells a resumed lease from a new one with the same name by UID.
				if resp.GetLeaseUid() != "a-1" {
					t.Fatalf("lease_uid = %q, want the assigned lease's a-1", resp.GetLeaseUid())
				}
				if tc.recorded != nil && resp.GetLeaseHooks().GetLeaseUid() != "a-1" {
					t.Fatalf("lease_hooks lease_uid = %q, want a-1", resp.GetLeaseHooks().GetLeaseUid())
				}
				if tc.recorded != nil && resp.GetLeaseHooks().GetClientName() != "recorded-client" {
					t.Fatalf("lease_hooks client_name = %q, want recorded-client", resp.GetLeaseHooks().GetClientName())
				}
				if tc.recorded != nil && resp.GetLeaseHooks().GetBeforeLease().GetPhase() != pb.LeaseHookPhase_LEASE_HOOK_PHASE_SUCCEEDED {
					t.Fatalf("lease_hooks beforeLease = %v, want SUCCEEDED", resp.GetLeaseHooks().GetBeforeLease())
				}
			case err := <-done:
				t.Fatalf("Status returned before sending: %v", err)
			case <-time.After(5 * time.Second):
				t.Fatal("timed out waiting for a StatusResponse")
			}
			cancel()
			if err := <-done; err != nil {
				t.Fatalf("Status after cancel: %v", err)
			}
		})
	}
}

// A leaseRef may outlive the lease it named. A new lease with that name is
// not assigned to this exporter until its own exporterRef says so.
func TestLeaseHooksIgnoreStaleLeaseReference(t *testing.T) {
	for _, state := range []string{"pending", "other-exporter", "ended", "deleted"} {
		t.Run(state, func(t *testing.T) {
			replacement := &jumpstarterdevv1alpha1.Lease{
				ObjectMeta: metav1.ObjectMeta{Name: "reused", Namespace: "default", UID: "new-uid"},
				Spec: jumpstarterdevv1alpha1.LeaseSpec{
					ClientRef: corev1.LocalObjectReference{Name: "new-client"},
					Context:   map[string]string{"owner": "new-client"},
				},
			}
			switch state {
			case "other-exporter":
				replacement.Status.ExporterRef = &corev1.LocalObjectReference{Name: "other-exporter"}
			case "ended":
				replacement.Status.ExporterRef = &corev1.LocalObjectReference{Name: "test-exporter"}
				replacement.Status.Ended = true
			}
			var objects []client.Object
			if state != "deleted" {
				objects = append(objects, replacement)
			}
			svc, c := leaseHooksService(t, jumpstarterdevv1alpha1.ExporterStatus{
				LeaseRef:          &corev1.LocalObjectReference{Name: "reused"},
				RecordsLeaseHooks: true,
				LeaseHooks: &jumpstarterdevv1alpha1.ExporterLeaseHooks{
					LeaseRef: corev1.LocalObjectReference{Name: "reused"}, LeaseUID: "old-uid",
					BeforeLease: &jumpstarterdevv1alpha1.LeaseHookStatus{
						Phase: jumpstarterdevv1alpha1.LeaseHookPhaseSucceeded, Attempts: 1,
					},
				},
			}, objects...)
			streamExporters(t, svc, c)
			streamCtx, cancel := context.WithTimeout(exporterRPCContext(context.Background()), 5*time.Second)
			defer cancel()
			stream := &capturingStatusStream{ctx: streamCtx, sent: make(chan *pb.StatusResponse, 1)}
			done := make(chan error, 1)
			go func() { done <- svc.Status(&pb.StatusRequest{}, stream) }()
			select {
			case resp := <-stream.sent:
				cancel()
				if err := <-done; err != nil {
					t.Fatalf("Status: %v", err)
				}
				if resp.GetLeased() || resp.LeaseName != nil || resp.LeaseUid != nil ||
					resp.ClientName != nil || len(resp.GetContext()) != 0 {
					t.Fatalf("stale leaseRef advertised an assignment: %v", resp)
				}
				if resp.GetLeaseHooks().GetLeaseUid() != "old-uid" {
					t.Fatalf("lost the old cleanup record: %v", resp)
				}
			case err := <-done:
				t.Fatalf("Status returned before reporting the owed cleanup: %v", err)
			case <-streamCtx.Done():
				t.Fatal("Status did not respond")
			}
			ctx := context.Background()
			_, err := svc.UpdateLeaseHooks(ctx, &pb.UpdateLeaseHooksRequest{
				LeaseName: "reused", LeaseUid: "new-uid",
				Hook: &pb.UpdateLeaseHooksRequest_BeforeLease{BeforeLease: &pb.LeaseHookState{
					Phase: pb.LeaseHookPhase_LEASE_HOOK_PHASE_RUNNING, Attempts: 1,
				}},
			})
			if status.Code(err) != codes.FailedPrecondition {
				t.Fatalf("setup for an unassigned lease: got %v, want FailedPrecondition", err)
			}
			_, err = svc.UpdateLeaseHooks(ctx, &pb.UpdateLeaseHooksRequest{
				LeaseName: "reused", LeaseUid: "old-uid",
				Hook: &pb.UpdateLeaseHooksRequest_AfterLease{AfterLease: &pb.LeaseHookState{
					Phase: pb.LeaseHookPhase_LEASE_HOOK_PHASE_RUNNING, Attempts: 1,
				}},
			})
			if err != nil {
				t.Fatalf("old cleanup must still be allowed: %v", err)
			}
			var exporter jumpstarterdevv1alpha1.Exporter
			if err := c.Get(ctx, client.ObjectKey{Namespace: "default", Name: "test-exporter"}, &exporter); err != nil {
				t.Fatal(err)
			}
			record := exporter.Status.LeaseHooks
			if record.LeaseUID != "old-uid" || record.AfterLease == nil ||
				record.AfterLease.Phase != jumpstarterdevv1alpha1.LeaseHookPhaseRunning {
				t.Fatalf("cleanup record was not preserved and started: %+v", record)
			}
		})
	}
}

// A start may have committed even when the exporter never received its reply.
// Once the lease is gone, retrying it must not authorize setup, but closing the
// matching attempt and skipping cleanup must release the assignment hold.
func TestSettleLeaseHookStartAfterLostReply(t *testing.T) {
	lease := &jumpstarterdevv1alpha1.Lease{
		ObjectMeta: metav1.ObjectMeta{Name: "lost-start", Namespace: "default", UID: "lost-start-uid"},
		Spec:       jumpstarterdevv1alpha1.LeaseSpec{ClientRef: corev1.LocalObjectReference{Name: "test-client"}},
		Status:     jumpstarterdevv1alpha1.LeaseStatus{ExporterRef: &corev1.LocalObjectReference{Name: "test-exporter"}},
	}
	svc, c := leaseHooksService(t, jumpstarterdevv1alpha1.ExporterStatus{
		LeaseRef: &corev1.LocalObjectReference{Name: lease.Name}, RecordsLeaseHooks: true,
	}, lease)
	req := &pb.UpdateLeaseHooksRequest{
		LeaseName: lease.Name, LeaseUid: string(lease.UID),
		Hook: &pb.UpdateLeaseHooksRequest_BeforeLease{BeforeLease: &pb.LeaseHookState{
			Phase: pb.LeaseHookPhase_LEASE_HOOK_PHASE_RUNNING, Attempts: 1,
		}},
	}
	ctx := context.Background()
	if _, err := svc.UpdateLeaseHooks(ctx, req); err != nil {
		t.Fatal(err)
	}
	if err := c.Delete(ctx, lease); err != nil {
		t.Fatal(err)
	}
	if _, err := svc.UpdateLeaseHooks(ctx, req); status.Code(err) != codes.FailedPrecondition {
		t.Fatalf("setup retry after deletion: got %v, want FailedPrecondition", err)
	}
	req.GetBeforeLease().Phase = pb.LeaseHookPhase_LEASE_HOOK_PHASE_FAILED
	if _, err := svc.UpdateLeaseHooks(ctx, req); err != nil {
		t.Fatalf("settle ambiguous start: %v", err)
	}
	req.Hook = &pb.UpdateLeaseHooksRequest_AfterLease{AfterLease: &pb.LeaseHookState{
		Phase: pb.LeaseHookPhase_LEASE_HOOK_PHASE_SKIPPED, Attempts: 1,
	}}
	if _, err := svc.UpdateLeaseHooks(ctx, req); err != nil {
		t.Fatalf("skip unused cleanup: %v", err)
	}
	var exporter jumpstarterdevv1alpha1.Exporter
	if err := c.Get(ctx, client.ObjectKey{Namespace: "default", Name: "test-exporter"}, &exporter); err != nil {
		t.Fatal(err)
	}
	if exporter.Status.LeaseHooks.OwesAfterLease() {
		t.Fatal("settled record still holds the exporter from new leases")
	}
}

func assertRotationDeniedEvent(t *testing.T, recorder *record.FakeRecorder, denied bool) {
	t.Helper()
	select {
	case event := <-recorder.Events:
		if !denied || !strings.Contains(event, "Warning RotationDenied") {
			t.Fatalf("unexpected event: %s", event)
		}
	default:
		if denied {
			t.Fatal("lineage denial did not emit a warning")
		}
	}
}

func TestControllerServiceRotateToken(t *testing.T) {
	scheme := k8sruntime.NewScheme()
	if err := jumpstarterdevv1alpha1.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	if err := corev1.AddToScheme(scheme); err != nil {
		t.Fatal(err)
	}
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}

	signer := oidc.NewSigner(key, "https://controller.example.com", "dummy")
	for _, tc := range []struct {
		name              string
		issuer            string
		audience          string
		subject           string
		wrongKey          bool
		expired           bool
		early             bool
		wrongStoredToken  bool
		missingSigner     bool
		missingSecret     bool
		missingCredential bool
		want              codes.Code
	}{
		{name: "successful rotation", want: codes.OK},
		{name: "outside renewal window", early: true, want: codes.PermissionDenied},
		{name: "unknown token lineage", wrongStoredToken: true, want: codes.PermissionDenied},
		{name: "external issuer", issuer: "https://idp.example.com", want: codes.PermissionDenied},
		{name: "external signature with internal issuer", wrongKey: true, want: codes.PermissionDenied},
		{name: "different exporter UID", subject: "exporter:default:test-exporter:other-uid", want: codes.PermissionDenied},
		{name: "wrong audience", audience: "other", want: codes.PermissionDenied},
		{name: "expired credential", expired: true, want: codes.PermissionDenied},
		{name: "missing credential", missingCredential: true, want: codes.InvalidArgument},
		{name: "missing signer", missingSigner: true, want: codes.FailedPrecondition},
		{name: "missing secret", missingSecret: true, want: codes.Internal},
	} {
		t.Run(tc.name, func(t *testing.T) {
			exporter := &jumpstarterdevv1alpha1.Exporter{
				ObjectMeta: metav1.ObjectMeta{Name: "test-exporter", Namespace: "default", UID: "uid"},
			}
			issuer, audience, subject := tc.issuer, tc.audience, tc.subject
			if issuer == "" {
				issuer = signer.Issuer()
			}
			if audience == "" {
				audience = signer.Audience()
			}
			if subject == "" {
				subject = exporter.InternalSubject()
			}
			credentialKey := key
			if tc.wrongKey {
				credentialKey, err = ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
				if err != nil {
					t.Fatal(err)
				}
			}
			now := time.Now()
			issuedAt, expiresAt := now.Add(-24*time.Hour), now.Add(time.Hour)
			if tc.expired {
				expiresAt = now.Add(-time.Hour)
			}
			if tc.early {
				issuedAt, expiresAt = now, now.Add(48*time.Hour)
			}
			credential, err := jwt.NewWithClaims(jwt.SigningMethodES256, jwt.RegisteredClaims{
				Issuer: issuer, Audience: []string{audience}, Subject: subject,
				IssuedAt: jwt.NewNumericDate(issuedAt), ExpiresAt: jwt.NewNumericDate(expiresAt),
			}).SignedString(credentialKey)
			if err != nil {
				t.Fatal(err)
			}
			secret := &corev1.Secret{
				ObjectMeta: metav1.ObjectMeta{Name: "test-exporter-exporter", Namespace: "default"},
				Data:       map[string][]byte{"token": []byte(credential)},
			}
			if tc.wrongStoredToken {
				secret.Data["token"] = []byte("different-token")
			}
			objects := []client.Object{exporter}
			if !tc.missingSecret {
				objects = append(objects, secret)
			}
			fakeClient := fake.NewClientBuilder().WithScheme(scheme).WithObjects(objects...).Build()
			recorder := record.NewFakeRecorder(10)
			svc := &ControllerService{
				Recorder: recorder,
				Client:   fakeClient,
				Authn:    &passingAuthenticator{userName: "test-user"},
				Authz:    passingAuthorizer{},
				Attr:     &exporterAttributesGetter{namespace: "default", name: "test-exporter"},
				Signer:   signer,
			}
			if tc.missingSigner {
				svc.Signer = nil
			}
			ctx := context.Background()
			if !tc.missingCredential {
				ctx = metadata.NewIncomingContext(ctx, metadata.Pairs("authorization", "Bearer "+credential))
			}
			resp, err := svc.RotateToken(ctx, &pb.RotateTokenRequest{})
			if status.Code(err) != tc.want {
				t.Fatalf("got %v, want %v: %v", status.Code(err), tc.want, err)
			}
			if tc.missingSecret {
				return
			}
			var updatedSecret corev1.Secret
			if err := fakeClient.Get(ctx, types.NamespacedName{Namespace: "default", Name: secret.Name}, &updatedSecret); err != nil {
				t.Fatal(err)
			}
			assertRotationDeniedEvent(t, recorder, tc.wrongStoredToken)
			if tc.want != codes.OK {
				if string(updatedSecret.Data["token"]) != string(secret.Data["token"]) {
					t.Fatal("rejected rotation changed credential")
				}
				return
			}
			if resp.Token == "" || resp.Token == credential {
				t.Fatal("expected a new token")
			}
			if err := signer.Validate(resp.Token); err != nil {
				t.Fatalf("invalid rotated token: %v", err)
			}
			expiry, err := signer.TokenExpiry(resp.Token)
			if err != nil {
				t.Fatal(err)
			}
			if resp.Expiry == nil || !resp.Expiry.AsTime().Equal(expiry) {
				t.Fatal("expiry does not match rotated token")
			}
			if string(updatedSecret.Data["token"]) != resp.Token {
				t.Fatal("secret does not contain rotated token")
			}
		})
	}
}
