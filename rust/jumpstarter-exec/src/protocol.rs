// NDJSON protocol messages for jumpstarter-exec.
//
// Communication between the exec client and the serve server uses
// newline-delimited JSON (NDJSON) over a Unix stream socket. The `connect`
// host agent speaks the same protocol inside a router stream (JEP-0021).
// Each message is a single JSON object terminated by a newline.
// Binary data (stdin/stdout/stderr) is base64-encoded.
//
// # Alternative approach considered: SCM_RIGHTS fd-passing
//
// We considered using `SCM_RIGHTS` ancillary data on Unix sockets to pass
// file descriptors (stdin/stdout/stderr pipes) directly from the client to
// the server. This "zero-copy" approach would let the server splice the
// client's actual file descriptors to the child process, avoiding the
// base64 encoding overhead entirely.
//
// However, the Rust standard library API for ancillary data
// (`unix_socket_ancillary_data`) is still unstable (nightly-only) as of
// Rust 1.92. Using it would require either:
// - Building with nightly Rust (not supported by Red Hat's rust-toolset)
// - Adding the `nix` crate (large dependency tree)
//
// When `unix_socket_ancillary_data` stabilizes, we should migrate to
// fd-passing for better performance with binary-heavy workloads.
// Tracking issue: https://github.com/rust-lang/rust/issues/76915

use serde::{Deserialize, Serialize};

/// Messages sent from the exec client to the serve server.
#[derive(Serialize, Deserialize, Debug, PartialEq)]
#[serde(tag = "type")]
pub enum ClientMessage {
    /// Request to execute a command.
    Exec {
        argv: Vec<String>,
        #[serde(default)]
        env: Vec<(String, String)>,
        #[serde(default)]
        cwd: Option<String>,
    },
    /// Ask the serve process to exit (tear down the runtime container).
    ///
    /// Used by the exporter sidecar on `exitOnLeaseEnd` / ExitAndReplace so
    /// the main container leaves and Kubernetes replaces the Pod. Without
    /// this, a native sidecar with `restartPolicy: Always` would simply
    /// restart while `jumpstarter-exec serve` kept running.
    Shutdown,
    /// Stdin data for the running child process (base64-encoded).
    Stdin { data: String },
    /// Close the child's stdin.
    StdinClose,
    /// Send a signal to the child process.
    Signal { signal: i32 },

    // File operations (JEP-0021). Only `connect` serves them, confined to its
    // base directory; `serve` answers them with an `unsupported` error. Each
    // is a whole session: one request, one `FileData`, `Done` or `Error`.
    /// Read a file. Answered with `FileData`, or `Error` of kind `not_found`.
    ReadFile { path: String },
    /// Create or replace a file (base64 `data`), creating parent directories.
    /// `mode` defaults to 0o600.
    WriteFile {
        path: String,
        data: String,
        #[serde(default)]
        mode: Option<u32>,
    },
    /// Remove a file or empty directory. A missing path is not an error.
    RemoveFile { path: String },
    /// Remove a directory tree. A missing path is not an error.
    RemoveAll { path: String },
    /// Create a directory and its parents.
    MkdirAll { path: String },
}

/// Messages sent from the serve server to the exec client.
#[derive(Serialize, Deserialize, Debug, PartialEq)]
#[serde(tag = "type")]
pub enum ServerMessage {
    /// Child process started successfully.
    Started { pid: u32 },
    /// Stdout data from the child process (base64-encoded).
    Stdout { data: String },
    /// Stderr data from the child process (base64-encoded).
    Stderr { data: String },
    /// Child process exited. `code` is None if killed by signal.
    Exit { code: Option<i32> },
    /// An error occurred.
    Error {
        message: String,
        /// Machine-readable cause, when there is one. Omitted when unset, so
        /// an `Error` without a kind encodes exactly as it always has.
        #[serde(default, skip_serializing_if = "Option::is_none")]
        kind: Option<ErrorKind>,
    },
    /// Contents of a file read with `ReadFile` (base64-encoded).
    FileData { data: String },
    /// A file operation completed.
    Done,
}

/// Why a request failed, for callers that branch on it.
#[derive(Serialize, Deserialize, Debug, PartialEq, Eq, Clone, Copy)]
#[serde(rename_all = "snake_case")]
pub enum ErrorKind {
    /// The path does not exist.
    NotFound,
    /// The host policy refused the request.
    Denied,
    /// This server does not offer the operation.
    Unsupported,
}

impl ServerMessage {
    /// An `Error` with no kind.
    pub fn error(message: impl Into<String>) -> Self {
        ServerMessage::Error {
            message: message.into(),
            kind: None,
        }
    }

    /// An `Error` of the given kind.
    pub fn error_kind(kind: ErrorKind, message: impl Into<String>) -> Self {
        ServerMessage::Error {
            message: message.into(),
            kind: Some(kind),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn client_exec_roundtrip() {
        let msg = ClientMessage::Exec {
            argv: vec!["echo".into(), "hello".into()],
            env: vec![("FOO".into(), "bar".into())],
            cwd: Some("/tmp".into()),
        };
        let json = serde_json::to_string(&msg).unwrap();
        let parsed: ClientMessage = serde_json::from_str(&json).unwrap();
        match parsed {
            ClientMessage::Exec { argv, env, cwd } => {
                assert_eq!(argv, vec!["echo", "hello"]);
                assert_eq!(env, vec![("FOO".to_string(), "bar".to_string())]);
                assert_eq!(cwd, Some("/tmp".into()));
            }
            _ => panic!("expected Exec"),
        }
    }

    #[test]
    fn client_exec_defaults() {
        let json = r#"{"type":"Exec","argv":["ls"]}"#;
        let msg: ClientMessage = serde_json::from_str(json).unwrap();
        match msg {
            ClientMessage::Exec { argv, env, cwd } => {
                assert_eq!(argv, vec!["ls"]);
                assert!(env.is_empty());
                assert!(cwd.is_none());
            }
            _ => panic!("expected Exec"),
        }
    }

    #[test]
    fn client_variants_roundtrip() {
        let cases: Vec<(&str, ClientMessage)> = vec![
            ("Shutdown", ClientMessage::Shutdown),
            (
                "Stdin",
                ClientMessage::Stdin {
                    data: "aGVsbG8=".into(),
                },
            ),
            ("StdinClose", ClientMessage::StdinClose),
            ("Signal", ClientMessage::Signal { signal: 15 }),
        ];
        for (label, msg) in cases {
            let json = serde_json::to_string(&msg).unwrap();
            let parsed: ClientMessage = serde_json::from_str(&json).unwrap();
            assert_eq!(
                serde_json::to_string(&parsed).unwrap(),
                json,
                "{label} roundtrip mismatch"
            );
        }
    }

    #[test]
    fn server_variants_roundtrip() {
        let cases: Vec<(&str, ServerMessage)> = vec![
            ("Started", ServerMessage::Started { pid: 42 }),
            (
                "Stdout",
                ServerMessage::Stdout {
                    data: "AAAA".into(),
                },
            ),
            ("Exit(0)", ServerMessage::Exit { code: Some(0) }),
            ("Exit(signal)", ServerMessage::Exit { code: None }),
            ("Error", ServerMessage::error("boom")),
            (
                "Error(kind)",
                ServerMessage::error_kind(ErrorKind::NotFound, "gone"),
            ),
            (
                "FileData",
                ServerMessage::FileData {
                    data: "aGk=".into(),
                },
            ),
            ("Done", ServerMessage::Done),
        ];
        for (label, msg) in cases {
            let json = serde_json::to_string(&msg).unwrap();
            let parsed: ServerMessage = serde_json::from_str(&json).unwrap();
            assert_eq!(parsed, msg, "{label} roundtrip mismatch");
        }
    }

    #[test]
    fn error_without_kind_encodes_as_before() {
        // Peers built before `kind` existed must see identical bytes.
        let json = serde_json::to_string(&ServerMessage::error("boom")).unwrap();
        assert_eq!(json, r#"{"type":"Error","message":"boom"}"#);
        let parsed: ServerMessage =
            serde_json::from_str(r#"{"type":"Error","message":"x"}"#).unwrap();
        assert_eq!(parsed, ServerMessage::error("x"));
    }

    #[test]
    fn error_kind_wire_names() {
        let json =
            serde_json::to_string(&ServerMessage::error_kind(ErrorKind::NotFound, "m")).unwrap();
        assert_eq!(json, r#"{"type":"Error","message":"m","kind":"not_found"}"#);
    }

    #[test]
    fn file_ops_roundtrip() {
        let cases = vec![
            ClientMessage::ReadFile {
                path: "/b/x".into(),
            },
            ClientMessage::WriteFile {
                path: "/b/x".into(),
                data: "aGk=".into(),
                mode: Some(0o644),
            },
            ClientMessage::RemoveFile {
                path: "/b/x".into(),
            },
            ClientMessage::RemoveAll {
                path: "/b/d".into(),
            },
            ClientMessage::MkdirAll {
                path: "/b/d".into(),
            },
        ];
        for msg in cases {
            let json = serde_json::to_string(&msg).unwrap();
            let parsed: ClientMessage = serde_json::from_str(&json).unwrap();
            assert_eq!(parsed, msg);
        }
        let msg: ClientMessage =
            serde_json::from_str(r#"{"type":"WriteFile","path":"/b/x","data":""}"#).unwrap();
        assert_eq!(
            msg,
            ClientMessage::WriteFile {
                path: "/b/x".into(),
                data: String::new(),
                mode: None
            }
        );
    }
}
