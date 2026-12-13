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
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"

	jumpstarterdevv1alpha1 "github.com/jumpstarter-dev/jumpstarter/controller/api/v1alpha1"
	pb "github.com/jumpstarter-dev/jumpstarter/controller/internal/protocol/jumpstarter/v1"
)

// An exporter session is the registration of one exporter process, kept in
// Exporter.Status.Session. Register opens a session with the next epoch,
// Unregister ends it, and a status report is applied only while its session is
// open and only if it is newer than the last one applied. The transitions are
// all here; each runs inside patchExporterStatus, on the state it overwrites.
//
// Requests without an epoch come from exporters that predate sessions (v0.9.0)
// and are applied unfenced, as before.

// openSession opens the session of a new registration. It replaces the
// previous session, open or ended, so nothing the previous process sends is
// applied any more.
func openSession(exporter *jumpstarterdevv1alpha1.Exporter) {
	var previous int64
	if exporter.Status.Session != nil {
		previous = exporter.Status.Session.Epoch
	}
	exporter.Status.Session = &jumpstarterdevv1alpha1.ExporterSession{
		Epoch: previous + 1,
		State: jumpstarterdevv1alpha1.ExporterSessionOpen,
	}
}

// admitReport decides whether a status report is applied, and records its
// sequence if so. The same sequence again is a retry of a report already
// applied: it is not applied twice (false, nil). A report from an ended or
// replaced session, or older than the last one applied, is refused.
func admitReport(exporter *jumpstarterdevv1alpha1.Exporter, req *pb.ReportStatusRequest) (bool, error) {
	if req.GetSessionEpoch() == 0 {
		return true, nil
	}
	session, err := currentSession(exporter, req.GetSessionEpoch())
	if err != nil {
		return false, err
	}
	switch session.State {
	case jumpstarterdevv1alpha1.ExporterSessionOpen:
		switch last := session.ReportSequence; {
		case req.GetSequence() > last:
			session.ReportSequence = req.GetSequence()
			return true, nil
		case req.GetSequence() == last:
			return false, nil
		default:
			return false, status.Errorf(codes.FailedPrecondition,
				"status report %d of exporter %s is older than report %d", req.GetSequence(), exporter.Name, last)
		}
	case jumpstarterdevv1alpha1.ExporterSessionEnded:
		return false, status.Errorf(codes.FailedPrecondition,
			"status report %d of exporter %s arrived after session %d ended", req.GetSequence(), exporter.Name, session.Epoch)
	}
	return false, unknownSessionState(exporter)
}

// endSession ends the session an Unregister names. Unregistering an ended
// session again changes nothing (false, nil): it is a retry whose answer was
// lost. Without an epoch the exporter is unregistered and the session left as
// it is, since that exporter does not know which session is its own.
func endSession(exporter *jumpstarterdevv1alpha1.Exporter, epoch int64) (bool, error) {
	if epoch == 0 {
		return true, nil
	}
	session, err := currentSession(exporter, epoch)
	if err != nil {
		return false, err
	}
	switch session.State {
	case jumpstarterdevv1alpha1.ExporterSessionOpen:
		session.State = jumpstarterdevv1alpha1.ExporterSessionEnded
		return true, nil
	case jumpstarterdevv1alpha1.ExporterSessionEnded:
		return false, nil
	}
	return false, unknownSessionState(exporter)
}

// currentSession returns the exporter's session if epoch names it, and refuses
// a request from a process that a later registration replaced.
func currentSession(exporter *jumpstarterdevv1alpha1.Exporter, epoch int64) (*jumpstarterdevv1alpha1.ExporterSession, error) {
	session := exporter.Status.Session
	if session == nil || session.Epoch != epoch {
		return nil, status.Errorf(codes.FailedPrecondition,
			"session epoch %d of exporter %s was replaced by a later registration", epoch, exporter.Name)
	}
	return session, nil
}

// unknownSessionState reports a session state the CRD's enum should have kept
// out of the API server.
func unknownSessionState(exporter *jumpstarterdevv1alpha1.Exporter) error {
	return status.Errorf(codes.Internal, "exporter %s has session state %q", exporter.Name, exporter.Status.Session.State)
}
