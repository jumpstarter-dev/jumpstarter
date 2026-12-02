//! End-to-end tests for `jumpstarter-exec connect` (JEP-0021).
//!
//! Each test runs the real binary against an in-process fake controller
//! (`HostAgentService`) and fake router (`RouterService`), then plays the
//! provisioner: it asks the agent to join a router stream and speaks the
//! NDJSON session protocol on the other end.
#![cfg(feature = "connect")]

use std::collections::HashMap;
use std::net::SocketAddr;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::sync::Arc;
use std::time::Duration;

use base64::{engine::general_purpose::STANDARD, Engine as _};
use jumpstarter_exec::connect::pb::hostagent::host_agent_service_server::{
    HostAgentService, HostAgentServiceServer,
};
use jumpstarter_exec::connect::pb::hostagent::{
    DialRequest, DialResponse, ListenRequest, ListenResponse, ReportStatusRequest,
    ReportStatusResponse,
};
use jumpstarter_exec::connect::pb::router::router_service_client::RouterServiceClient;
use jumpstarter_exec::connect::pb::router::router_service_server::{
    RouterService, RouterServiceServer,
};
use jumpstarter_exec::connect::pb::router::{FrameType, StreamRequest, StreamResponse};
use jumpstarter_exec::protocol::{ClientMessage, ErrorKind, ServerMessage};
use tempfile::TempDir;
use tokio::sync::{mpsc, Mutex, Notify};
use tokio_stream::wrappers::{ReceiverStream, TcpListenerStream};
use tokio_stream::StreamExt;
use tonic::{Request, Response, Status, Streaming};

const NAMESPACE: &str = "lab";
const NAME: &str = "host-01";

// --- fake controller ---------------------------------------------------------

#[derive(Default)]
struct ControllerState {
    /// Sender of the current Listen stream, if an agent is connected.
    listener: Option<mpsc::Sender<Result<ListenResponse, Status>>>,
    /// Bearer tokens presented on each Listen, in order.
    listen_tokens: Vec<String>,
    /// Identity metadata of the last Listen.
    identity: HashMap<String, String>,
    reports: Vec<ReportStatusRequest>,
}

#[derive(Clone, Default)]
struct FakeController {
    state: Arc<Mutex<ControllerState>>,
    changed: Arc<Notify>,
}

fn header(req: &Request<impl Sized>, key: &str) -> String {
    req.metadata()
        .get(key)
        .and_then(|v| v.to_str().ok())
        .unwrap_or_default()
        .to_string()
}

#[tonic::async_trait]
impl HostAgentService for FakeController {
    type ListenStream = ReceiverStream<Result<ListenResponse, Status>>;

    async fn listen(
        &self,
        req: Request<ListenRequest>,
    ) -> Result<Response<Self::ListenStream>, Status> {
        let (tx, rx) = mpsc::channel(8);
        {
            let mut st = self.state.lock().await;
            st.listen_tokens.push(header(&req, "authorization"));
            st.identity = [
                "jumpstarter-kind",
                "jumpstarter-namespace",
                "jumpstarter-name",
            ]
            .iter()
            .map(|k| (k.to_string(), header(&req, k)))
            .collect();
            st.listener = Some(tx);
        }
        self.changed.notify_waiters();
        Ok(Response::new(ReceiverStream::new(rx)))
    }

    async fn report_status(
        &self,
        req: Request<ReportStatusRequest>,
    ) -> Result<Response<ReportStatusResponse>, Status> {
        self.state.lock().await.reports.push(req.into_inner());
        self.changed.notify_waiters();
        Ok(Response::new(ReportStatusResponse {}))
    }

    async fn dial(&self, _: Request<DialRequest>) -> Result<Response<DialResponse>, Status> {
        Err(Status::unimplemented(
            "the test plays the provisioner itself",
        ))
    }
}

impl FakeController {
    /// Wait until `pred` holds for the state.
    async fn wait_for<T>(&self, mut pred: impl FnMut(&ControllerState) -> Option<T>) -> T {
        let deadline = tokio::time::Instant::now() + Duration::from_secs(20);
        loop {
            let notified = self.changed.notified();
            if let Some(v) = pred(&*self.state.lock().await) {
                return v;
            }
            assert!(
                tokio::time::timeout_at(deadline, notified).await.is_ok(),
                "timed out waiting for the agent"
            );
        }
    }

    /// Ask the connected agent to join router stream `token`.
    async fn dial(&self, router: SocketAddr, token: &str) {
        let tx = self.wait_for(|st| st.listener.clone()).await;
        tx.send(Ok(ListenResponse {
            router_endpoint: format!("http://{router}"),
            router_token: token.to_string(),
        }))
        .await
        .expect("agent listening");
    }

    /// End the current Listen stream, as a controller restart would.
    async fn drop_listener(&self) {
        self.state.lock().await.listener = None;
    }
}

// --- fake router -------------------------------------------------------------

type Peer = (
    Streaming<StreamRequest>,
    mpsc::Sender<Result<StreamResponse, Status>>,
);

/// Pairs two streams presenting the same token, like the Go router: frames
/// are relayed both ways, and both response streams end only once both
/// directions are done (a half-close is not relayed).
#[derive(Clone, Default)]
struct FakeRouter {
    pending: Arc<Mutex<HashMap<String, Peer>>>,
}

#[tonic::async_trait]
impl RouterService for FakeRouter {
    type StreamStream = ReceiverStream<Result<StreamResponse, Status>>;

    async fn stream(
        &self,
        req: Request<Streaming<StreamRequest>>,
    ) -> Result<Response<Self::StreamStream>, Status> {
        let token = header(&req, "authorization")
            .strip_prefix("Bearer ")
            .ok_or_else(|| Status::unauthenticated("no token"))?
            .to_string();
        let (tx, rx) = mpsc::channel(16);
        let inbound = req.into_inner();
        let mut pending = self.pending.lock().await;
        match pending.remove(&token) {
            None => {
                pending.insert(token, (inbound, tx));
            }
            Some((peer_in, peer_tx)) => {
                tokio::spawn(async move {
                    let mut a = tokio::spawn(relay(inbound, peer_tx.clone()));
                    let mut b = tokio::spawn(relay(peer_in, tx.clone()));
                    // Like Go's Forward: done when both directions are, or
                    // at once when either caller goes away (its context is
                    // cancelled, modelled here as its response receiver
                    // being dropped).
                    tokio::select! {
                        _ = async { let _ = (&mut a).await; let _ = (&mut b).await; } => {}
                        () = tx.closed() => {}
                        () = peer_tx.closed() => {}
                    }
                    a.abort();
                    b.abort();
                });
            }
        }
        Ok(Response::new(ReceiverStream::new(rx)))
    }
}

async fn relay(
    mut from: Streaming<StreamRequest>,
    to: mpsc::Sender<Result<StreamResponse, Status>>,
) {
    while let Some(Ok(frame)) = from.next().await {
        let resp = StreamResponse {
            payload: frame.payload,
            frame_type: frame.frame_type,
        };
        if to.send(Ok(resp)).await.is_err() {
            break;
        }
    }
}

async fn serve(routes: tonic::service::Routes) -> SocketAddr {
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    tokio::spawn(async move {
        tonic::transport::Server::builder()
            .add_routes(routes)
            .serve_with_incoming(TcpListenerStream::new(listener))
            .await
            .unwrap();
    });
    addr
}

// --- the agent ----------------------------------------------------------------

struct Agent {
    child: Child,
    _dir: TempDir,
    base: PathBuf,
    token_file: PathBuf,
}

impl Drop for Agent {
    fn drop(&mut self) {
        let _ = self.child.kill();
        let _ = self.child.wait();
    }
}

struct Lab {
    controller: FakeController,
    router: SocketAddr,
    agent: Agent,
}

async fn lab(allow: &[&str]) -> Lab {
    let controller = FakeController::default();
    let controller_addr = serve(tonic::service::Routes::new(HostAgentServiceServer::new(
        controller.clone(),
    )))
    .await;
    let router = serve(tonic::service::Routes::new(RouterServiceServer::new(
        FakeRouter::default(),
    )))
    .await;

    let dir = TempDir::new().unwrap();
    let base = dir.path().join("base");
    std::fs::create_dir_all(base.join("instance-a")).unwrap();
    let token_file = dir.path().join("token");
    std::fs::write(&token_file, "token-1\n").unwrap();

    let mut cmd = Command::new(env!("CARGO_BIN_EXE_jumpstarter-exec"));
    cmd.args(["connect", "--endpoint"])
        .arg(format!("http://{controller_addr}"))
        .args(["--namespace", NAMESPACE, "--name", NAME])
        .arg("--token-file")
        .arg(&token_file)
        .arg("--base-dir")
        .arg(&base)
        .args(["--status-interval", "1"]);
    for a in allow {
        cmd.args(["--allow", a]);
    }
    let child = cmd
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .spawn()
        .expect("spawn jumpstarter-exec connect");
    let base = std::fs::canonicalize(&base).unwrap();
    Lab {
        controller,
        router,
        agent: Agent {
            child,
            _dir: dir,
            base,
            token_file,
        },
    }
}

// --- the provisioner's end of a session ----------------------------------------

type Call = tokio::task::JoinHandle<Result<Response<Streaming<StreamResponse>>, Status>>;

struct Session {
    tx: Option<mpsc::Sender<StreamRequest>>,
    call: Option<Call>,
    inbound: Option<Streaming<StreamResponse>>,
    buf: Vec<u8>,
}

impl Session {
    async fn send(&self, msg: &ClientMessage) {
        let mut line = serde_json::to_vec(msg).unwrap();
        line.push(b'\n');
        // Split across frames: the agent must not rely on frame boundaries.
        let mid = line.len() / 2;
        for part in [&line[..mid], &line[mid..]] {
            self.tx
                .as_ref()
                .expect("open")
                .send(StreamRequest {
                    payload: part.to_vec(),
                    frame_type: FrameType::Data as i32,
                })
                .await
                .expect("router stream open");
        }
    }

    /// Next message from the agent, or None when the stream ends.
    async fn next(&mut self) -> Option<ServerMessage> {
        loop {
            if let Some(pos) = self.buf.iter().position(|&b| b == b'\n') {
                let line: Vec<u8> = self.buf.drain(..=pos).collect();
                return Some(serde_json::from_slice(&line).expect("valid NDJSON from agent"));
            }
            if self.inbound.is_none() {
                let call = self.call.take()?;
                self.inbound = Some(call.await.unwrap().expect("router stream").into_inner());
            }
            let frame = tokio::time::timeout(
                Duration::from_secs(20),
                self.inbound.as_mut().unwrap().message(),
            )
            .await
            .expect("agent replied in time");
            match frame {
                Ok(Some(f)) => self.buf.extend_from_slice(&f.payload),
                _ => return None,
            }
        }
    }

    async fn read_until_terminal(&mut self) -> Vec<ServerMessage> {
        let mut msgs = Vec::new();
        while let Some(m) = self.next().await {
            let terminal = matches!(
                m,
                ServerMessage::Exit { .. }
                    | ServerMessage::Error { .. }
                    | ServerMessage::FileData { .. }
                    | ServerMessage::Done
            );
            msgs.push(m);
            if terminal {
                break;
            }
        }
        msgs
    }

    /// Close our side, as the provisioner does after the terminal message.
    fn close(&mut self) {
        self.tx = None;
    }
}

impl Lab {
    async fn open(&self, token: &str) -> Session {
        self.controller.dial(self.router, token).await;
        let mut client = RouterServiceClient::connect(format!("http://{}", self.router))
            .await
            .unwrap();
        let (tx, rx) = mpsc::channel(16);
        let mut req = Request::new(ReceiverStream::new(rx));
        req.metadata_mut()
            .insert("authorization", format!("Bearer {token}").parse().unwrap());
        // The router answers once both sides joined, so the call is resolved
        // lazily and requests can be sent before it returns.
        let call = tokio::spawn(async move { client.stream(req).await });
        Session {
            tx: Some(tx),
            call: Some(call),
            inbound: None,
            buf: Vec::new(),
        }
    }

    /// One whole request/reply session.
    async fn request(&self, token: &str, msg: &ClientMessage) -> Vec<ServerMessage> {
        let mut s = self.open(token).await;
        s.send(msg).await;
        let msgs = s.read_until_terminal().await;
        s.close();
        msgs
    }

    fn path(&self, rel: &str) -> String {
        self.agent.base.join(rel).to_str().unwrap().to_string()
    }
}

fn exec(argv: &[&str]) -> ClientMessage {
    ClientMessage::Exec {
        argv: argv.iter().map(|s| s.to_string()).collect(),
        env: vec![],
        cwd: None,
    }
}

fn stdout(msgs: &[ServerMessage]) -> String {
    msgs.iter()
        .filter_map(|m| match m {
            ServerMessage::Stdout { data } => Some(STANDARD.decode(data).unwrap()),
            _ => None,
        })
        .flatten()
        .map(char::from)
        .collect()
}

fn exit_code(msgs: &[ServerMessage]) -> Option<Option<i32>> {
    msgs.iter().find_map(|m| match m {
        ServerMessage::Exit { code } => Some(*code),
        _ => None,
    })
}

fn error_kind(msgs: &[ServerMessage]) -> Option<ErrorKind> {
    match msgs.last() {
        Some(ServerMessage::Error { kind, .. }) => *kind,
        _ => None,
    }
}

// --- tests --------------------------------------------------------------------

#[tokio::test(flavor = "multi_thread")]
async fn authenticates_as_host_agent() {
    let lab = lab(&[]).await;
    let (tokens, identity) = lab
        .controller
        .wait_for(|st| {
            (!st.listen_tokens.is_empty()).then(|| (st.listen_tokens.clone(), st.identity.clone()))
        })
        .await;
    assert_eq!(tokens, vec!["Bearer token-1"]);
    assert_eq!(identity["jumpstarter-kind"], "HostAgent");
    assert_eq!(identity["jumpstarter-namespace"], NAMESPACE);
    assert_eq!(identity["jumpstarter-name"], NAME);
}

#[tokio::test(flavor = "multi_thread")]
async fn exec_over_router() {
    let lab = lab(&[]).await;
    let msgs = lab.request("s1", &exec(&["echo", "hello", "world"])).await;
    assert!(
        matches!(msgs.first(), Some(ServerMessage::Started { .. })),
        "{msgs:?}"
    );
    assert_eq!(stdout(&msgs), "hello world\n");
    assert_eq!(exit_code(&msgs), Some(Some(0)));

    let msgs = lab.request("s2", &exec(&["sh", "-c", "exit 3"])).await;
    assert_eq!(exit_code(&msgs), Some(Some(3)));
}

#[tokio::test(flavor = "multi_thread")]
async fn exec_runs_in_base_dir_and_forwards_stdin() {
    let lab = lab(&[]).await;
    let msgs = lab.request("pwd", &exec(&["pwd"])).await;
    assert_eq!(
        std::fs::canonicalize(stdout(&msgs).trim()).unwrap(),
        lab.agent.base
    );

    let mut s = lab.open("cat").await;
    s.send(&exec(&["cat"])).await;
    s.send(&ClientMessage::Stdin {
        data: STANDARD.encode(b"piped through the router"),
    })
    .await;
    s.send(&ClientMessage::StdinClose).await;
    let msgs = s.read_until_terminal().await;
    s.close();
    assert_eq!(stdout(&msgs), "piped through the router");
    assert_eq!(exit_code(&msgs), Some(Some(0)));
}

#[tokio::test(flavor = "multi_thread")]
async fn concurrent_sessions() {
    let lab = Arc::new(lab(&[]).await);
    let mut tasks = Vec::new();
    for i in 0..8 {
        let lab = Arc::clone(&lab);
        tasks.push(tokio::spawn(async move {
            let msgs = lab
                .request(
                    &format!("c{i}"),
                    &exec(&["sh", "-c", &format!("sleep 0.2; echo {i}")]),
                )
                .await;
            assert_eq!(stdout(&msgs).trim(), i.to_string());
        }));
    }
    for t in tasks {
        t.await.unwrap();
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn file_operations() {
    let lab = lab(&[]).await;
    let dir = lab.path("inst/sub");
    let file = lab.path("inst/sub/config.yaml");

    let msgs = lab
        .request("m", &ClientMessage::MkdirAll { path: dir.clone() })
        .await;
    assert_eq!(msgs, vec![ServerMessage::Done]);
    assert!(Path::new(&dir).is_dir());

    let content = b"token: secret\n".repeat(10_000); // spans many frames
    let msgs = lab
        .request(
            "w",
            &ClientMessage::WriteFile {
                path: file.clone(),
                data: STANDARD.encode(&content),
                mode: None,
            },
        )
        .await;
    assert_eq!(msgs, vec![ServerMessage::Done]);
    use std::os::unix::fs::PermissionsExt;
    let mode = std::fs::metadata(&file).unwrap().permissions().mode() & 0o777;
    assert_eq!(mode, 0o600, "configs carry tokens");

    let msgs = lab
        .request("r", &ClientMessage::ReadFile { path: file.clone() })
        .await;
    match msgs.as_slice() {
        [ServerMessage::FileData { data }] => assert_eq!(STANDARD.decode(data).unwrap(), content),
        other => panic!("{other:?}"),
    }

    let msgs = lab
        .request(
            "nf",
            &ClientMessage::ReadFile {
                path: lab.path("inst/missing"),
            },
        )
        .await;
    assert_eq!(error_kind(&msgs), Some(ErrorKind::NotFound));

    let msgs = lab
        .request("rm", &ClientMessage::RemoveFile { path: file.clone() })
        .await;
    assert_eq!(msgs, vec![ServerMessage::Done]);
    assert!(!Path::new(&file).exists());
    let msgs = lab
        .request("rm2", &ClientMessage::RemoveFile { path: file.clone() })
        .await;
    assert_eq!(msgs, vec![ServerMessage::Done], "absent is not an error");

    let msgs = lab
        .request(
            "ra",
            &ClientMessage::RemoveAll {
                path: lab.path("inst"),
            },
        )
        .await;
    assert_eq!(msgs, vec![ServerMessage::Done]);
    assert!(!Path::new(&lab.path("inst")).exists());
    assert!(lab.agent.base.is_dir());
}

#[tokio::test(flavor = "multi_thread")]
async fn file_operations_are_confined() {
    let lab = lab(&[]).await;
    let outside = TempDir::new().unwrap();
    let victim = outside.path().join("victim");
    std::fs::write(&victim, "keep").unwrap();
    let base = lab.agent.base.to_str().unwrap().to_string();

    for msg in [
        ClientMessage::ReadFile {
            path: "/etc/hosts".into(),
        },
        ClientMessage::WriteFile {
            path: victim.to_str().unwrap().into(),
            data: STANDARD.encode(b"x"),
            mode: None,
        },
        ClientMessage::RemoveFile {
            path: victim.to_str().unwrap().into(),
        },
        ClientMessage::RemoveAll {
            path: format!("{base}/../"),
        },
        ClientMessage::RemoveAll { path: base.clone() },
        ClientMessage::MkdirAll {
            path: "relative/dir".into(),
        },
    ] {
        let msgs = lab.request("deny", &msg).await;
        assert_eq!(
            error_kind(&msgs),
            Some(ErrorKind::Denied),
            "{msg:?} → {msgs:?}"
        );
    }
    assert_eq!(std::fs::read_to_string(&victim).unwrap(), "keep");
    assert!(lab.agent.base.is_dir());

    let msgs = lab
        .request(
            "cwd",
            &ClientMessage::Exec {
                argv: vec!["pwd".into()],
                env: vec![],
                cwd: Some("/".into()),
            },
        )
        .await;
    assert_eq!(error_kind(&msgs), Some(ErrorKind::Denied));
}

#[tokio::test(flavor = "multi_thread")]
async fn allowlist_and_environment_policy() {
    let lab = lab(&["/bin/echo"]).await;

    let msgs = lab.request("ok", &exec(&["/bin/echo", "allowed"])).await;
    assert_eq!(stdout(&msgs), "allowed\n");

    for argv in [&["/bin/sh", "-c", "true"][..], &["echo", "bare name"][..]] {
        let msgs = lab.request("no", &exec(argv)).await;
        assert_eq!(error_kind(&msgs), Some(ErrorKind::Denied), "{argv:?}");
    }

    let msgs = lab
        .request(
            "env",
            &ClientMessage::Exec {
                argv: vec!["/bin/echo".into()],
                env: vec![("DYLD_INSERT_LIBRARIES".into(), "/tmp/x.dylib".into())],
                cwd: None,
            },
        )
        .await;
    assert_eq!(error_kind(&msgs), Some(ErrorKind::Denied));

    let msgs = lab.request("stop", &ClientMessage::Shutdown).await;
    assert_eq!(error_kind(&msgs), Some(ErrorKind::Denied));
    // Still serving after the refused Shutdown.
    let msgs = lab
        .request("again", &exec(&["/bin/echo", "still here"]))
        .await;
    assert_eq!(stdout(&msgs), "still here\n");
}

#[tokio::test(flavor = "multi_thread")]
async fn peer_disconnect_terminates_child() {
    let lab = lab(&[]).await;
    let mut s = lab.open("sleep").await;
    s.send(&exec(&["sleep", "60"])).await;
    let pid = match s.next().await {
        Some(ServerMessage::Started { pid }) => pid,
        other => panic!("{other:?}"),
    };
    // The provisioner goes away mid-command.
    drop(s);
    let deadline = std::time::Instant::now() + Duration::from_secs(20);
    while unsafe { libc_kill(pid as i32, 0) } == 0 {
        assert!(std::time::Instant::now() < deadline, "child {pid} survived");
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
}

extern "C" {
    #[link_name = "kill"]
    fn libc_kill(pid: i32, sig: i32) -> i32;
}

#[tokio::test(flavor = "multi_thread")]
async fn reports_status() {
    let lab = lab(&[]).await;
    let report = lab
        .controller
        .wait_for(|st| st.reports.last().cloned())
        .await;
    assert_eq!(report.os, std::env::consts::OS);
    assert_eq!(report.arch, std::env::consts::ARCH);
    assert_eq!(Path::new(&report.base_dir), lab.agent.base);
    assert_eq!(report.instances, vec!["instance-a"]);
    assert!(report.cpus > 0);
    assert!(report.memory_bytes > 0);
    assert!(!report.agent_version.is_empty());

    // Instances follow the base directory.
    std::fs::create_dir(lab.agent.base.join("instance-b")).unwrap();
    lab.controller
        .wait_for(|st| {
            st.reports
                .last()
                .filter(|r| r.instances == ["instance-a", "instance-b"])
                .map(|_| ())
        })
        .await;
}

#[tokio::test(flavor = "multi_thread")]
async fn reconnects_and_rereads_token() {
    let lab = lab(&[]).await;
    lab.controller
        .wait_for(|st| (st.listen_tokens.len() == 1).then_some(()))
        .await;

    std::fs::write(&lab.agent.token_file, "token-2").unwrap();
    lab.controller.drop_listener().await;

    let tokens = lab
        .controller
        .wait_for(|st| (st.listen_tokens.len() >= 2).then(|| st.listen_tokens.clone()))
        .await;
    assert_eq!(tokens[1], "Bearer token-2");

    // And it serves sessions on the new stream.
    let msgs = lab.request("after", &exec(&["echo", "back"])).await;
    assert_eq!(stdout(&msgs), "back\n");
}
