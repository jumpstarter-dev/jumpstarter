//! `jumpstarter-exec connect`: the dial-out host agent (JEP-0021).
//!
//! The agent opens a long-lived, authenticated `HostAgentService.Listen`
//! stream to the controller, through the ingress exporters already use.
//! Nothing listens on the host. When a provisioner calls `Dial`, the
//! controller sends the agent a router endpoint and stream token. The agent
//! joins that router stream and serves one NDJSON session on it, with the
//! same handler `serve` uses for a Unix socket connection, under the
//! host-local [`Policy`].
//!
//! The router stream is bridged to the handler through an in-process socket
//! pair, so exec semantics (stdin, signals, SIGTERM on disconnect, exit
//! codes) are exactly those of `serve`.

use std::collections::{BTreeMap, HashMap};
use std::path::PathBuf;
use std::sync::Arc;
use std::time::{Duration, Instant};

use serde_json::json;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::sync::{mpsc, Mutex};
use tokio_stream::wrappers::ReceiverStream;
use tonic::metadata::MetadataValue;
use tonic::service::Interceptor;
use tonic::transport::{Certificate, Channel, ClientTlsConfig, Endpoint};
use tonic::{Request, Status};

use crate::log::{LogFormat, Logger};
use crate::policy::Policy;
use crate::server::{handle_session, RuntimeState};

/// Generated gRPC stubs.
pub mod pb {
    /// `jumpstarter.v1`: only the router service is compiled.
    pub mod router {
        tonic::include_proto!("jumpstarter.v1");
    }
    /// `jumpstarter.hostagent.v1`.
    pub mod hostagent {
        tonic::include_proto!("jumpstarter.hostagent.v1");
    }
}

use pb::hostagent::host_agent_service_client::HostAgentServiceClient;
use pb::hostagent::{ListenRequest, ReportStatusRequest};
use pb::router::router_service_client::RouterServiceClient;
use pb::router::{FrameType, StreamRequest};

/// Payload size of the DATA frames the agent sends.
const FRAME_BYTES: usize = 32 * 1024;

/// How long a finished session waits for the peer to read its last frames
/// and close the stream before the agent drops it.
const SESSION_LINGER: Duration = Duration::from_secs(30);

/// Reconnect backoff bounds.
const BACKOFF_MIN: Duration = Duration::from_secs(1);
const BACKOFF_MAX: Duration = Duration::from_secs(60);

/// A `Listen` that lasted this long resets the backoff.
const BACKOFF_RESET_AFTER: Duration = Duration::from_secs(60);

/// Options for `connect`.
pub struct ConnectOptions {
    /// Controller gRPC endpoint, `host:port`. `http://host:port` is accepted
    /// for loopback hosts only, for tests and local development.
    pub endpoint: String,
    /// Namespace of the `HostAgent`.
    pub namespace: String,
    /// Name of the `HostAgent`.
    pub name: String,
    /// File holding the agent's token, re-read on every reconnect.
    pub token_file: PathBuf,
    /// PEM CA bundle to verify the controller and routers. When unset, the
    /// operating system's trust store is used.
    pub ca_file: Option<PathBuf>,
    /// Host-local policy.
    pub policy: Policy,
    /// Interval between `ReportStatus` calls.
    pub status_interval: Duration,
    /// Version reported to the controller.
    pub agent_version: String,
    pub debug: bool,
    pub log_format: LogFormat,
    pub log_fields: BTreeMap<String, String>,
}

/// Run the agent until the process is told to stop.
pub fn run(opts: ConnectOptions) -> std::io::Result<()> {
    let runtime = tokio::runtime::Builder::new_multi_thread()
        .worker_threads(2)
        .enable_all()
        .build()?;
    runtime.block_on(async move {
        let agent = Arc::new(Agent::new(opts)?);
        tokio::select! {
            () = Arc::clone(&agent).run() => {}
            () = shutdown_signal() => {
                agent.log.info("stopping", &[]);
                agent.terminate_children();
            }
        }
        Ok(())
    })
}

async fn shutdown_signal() {
    use tokio::signal::unix::{signal, SignalKind};
    let (Ok(mut term), Ok(mut int)) = (
        signal(SignalKind::terminate()),
        signal(SignalKind::interrupt()),
    ) else {
        std::future::pending::<()>().await;
        return;
    };
    tokio::select! {
        _ = term.recv() => {}
        _ = int.recv() => {}
    }
}

type BoxError = Box<dyn std::error::Error + Send + Sync>;

struct Agent {
    opts: ConnectOptions,
    log: Arc<Logger>,
    policy: Arc<Policy>,
    state: Arc<RuntimeState>,
    ca: Option<Certificate>,
    routers: Mutex<HashMap<String, Channel>>,
}

impl Agent {
    fn new(opts: ConnectOptions) -> std::io::Result<Self> {
        // Fail at startup, not on first connect, if the endpoint is unusable.
        Target::parse(&opts.endpoint).map_err(std::io::Error::other)?;
        let ca = match &opts.ca_file {
            Some(path) => Some(Certificate::from_pem(std::fs::read(path).map_err(|e| {
                std::io::Error::other(format!("read CA file {}: {e}", path.display()))
            })?)),
            None => None,
        };
        let log = Arc::new(Logger::new(
            opts.log_format,
            opts.debug,
            opts.log_fields.clone(),
        ));
        Ok(Self {
            policy: Arc::new(opts.policy.clone()),
            log,
            state: Arc::new(RuntimeState::new()),
            ca,
            routers: Mutex::new(HashMap::new()),
            opts,
        })
    }

    fn terminate_children(&self) {
        for pid in self.state.child_pids() {
            unsafe {
                libc::kill(pid as i32, libc::SIGTERM);
            }
        }
    }

    /// Stay connected to the controller, reconnecting with backoff.
    async fn run(self: Arc<Self>) {
        let mut backoff = BACKOFF_MIN;
        loop {
            let started = Instant::now();
            match Arc::clone(&self).listen().await {
                Ok(()) => self.log.info(
                    "controller closed the listen stream",
                    &[("endpoint", json!(self.opts.endpoint))],
                ),
                Err(e) => self.log.error(
                    "connection to controller failed",
                    &[
                        ("endpoint", json!(self.opts.endpoint)),
                        ("error", json!(e.to_string())),
                    ],
                ),
            }
            if started.elapsed() >= BACKOFF_RESET_AFTER {
                backoff = BACKOFF_MIN;
            }
            tokio::time::sleep(jitter(backoff)).await;
            backoff = (backoff * 2).min(BACKOFF_MAX);
        }
    }

    /// One `Listen` stream: serve a session per response, and report status
    /// while it lasts.
    async fn listen(self: Arc<Self>) -> Result<(), BoxError> {
        let token = read_token(&self.opts.token_file)?;
        let channel = self.channel(&self.opts.endpoint).await?;
        let auth = AgentAuth::new(&token, &self.opts.namespace, &self.opts.name)?;
        let mut client = HostAgentServiceClient::with_interceptor(channel, auth);

        let mut stream = client
            .listen(ListenRequest {
                agent_version: self.opts.agent_version.clone(),
            })
            .await?
            .into_inner();
        self.log.info(
            "connected",
            &[
                ("endpoint", json!(self.opts.endpoint)),
                ("namespace", json!(self.opts.namespace)),
                ("name", json!(self.opts.name)),
            ],
        );

        let reporter = tokio::spawn(Arc::clone(&self).report_status(client.clone()));
        let result = loop {
            match stream.message().await {
                Ok(Some(dial)) => {
                    let agent = Arc::clone(&self);
                    tokio::spawn(async move {
                        let endpoint = dial.router_endpoint.clone();
                        if let Err(e) = agent
                            .session(&dial.router_endpoint, &dial.router_token)
                            .await
                        {
                            agent.log.error(
                                "session failed",
                                &[("router", json!(endpoint)), ("error", json!(e.to_string()))],
                            );
                        }
                    });
                }
                Ok(None) => break Ok(()),
                Err(status) => break Err(status.into()),
            }
        };
        reporter.abort();
        result
    }

    async fn report_status(
        self: Arc<Self>,
        mut client: HostAgentServiceClient<
            tonic::service::interceptor::InterceptedService<Channel, AgentAuth>,
        >,
    ) {
        let mut tick = tokio::time::interval(self.opts.status_interval);
        loop {
            tick.tick().await;
            let report = self.status();
            if let Err(e) = client.report_status(report).await {
                self.log.error(
                    "status report failed",
                    &[("error", json!(e.message().to_string()))],
                );
            }
        }
    }

    fn status(&self) -> ReportStatusRequest {
        ReportStatusRequest {
            agent_version: self.opts.agent_version.clone(),
            os: std::env::consts::OS.to_string(),
            arch: std::env::consts::ARCH.to_string(),
            uid: i64::from(unsafe { libc::getuid() }),
            base_dir: self.policy.base_dir().to_string_lossy().into_owned(),
            cpus: std::thread::available_parallelism()
                .map(|n| n.get() as u32)
                .unwrap_or(0),
            memory_bytes: memory_bytes(),
            instances: self.policy.instances(),
        }
    }

    /// Join one router stream and serve one session on it.
    async fn session(&self, router_endpoint: &str, router_token: &str) -> Result<(), BoxError> {
        let channel = self.router_channel(router_endpoint).await?;
        let (tx, rx) = mpsc::channel::<StreamRequest>(16);
        let mut request = Request::new(ReceiverStream::new(rx));
        request
            .metadata_mut()
            .insert("authorization", bearer(router_token)?);

        // The router answers once the other side has joined, so the bridge is
        // set up first and the call awaited without holding anything up.
        let (handler_end, bridge_end) = std::os::unix::net::UnixStream::pair()?;
        bridge_end.set_nonblocking(true)?;
        let (mut from_handler, mut to_handler) =
            tokio::net::UnixStream::from_std(bridge_end)?.into_split();

        let mut inbound = RouterServiceClient::new(channel)
            .stream(request)
            .await?
            .into_inner();
        self.log
            .debug("session started", &[("router", json!(router_endpoint))]);

        let (log, policy, state) = (
            Arc::clone(&self.log),
            Arc::clone(&self.policy),
            Arc::clone(&self.state),
        );
        let handler = tokio::task::spawn_blocking(move || {
            if let Err(e) = handle_session(handler_end, Arc::clone(&log), policy, state) {
                log.error("session error", &[("error", json!(e.to_string()))]);
            }
        });

        // Router → handler. When the peer goes away, close the handler's
        // input: an Exec child then gets SIGTERM, as on a `serve` disconnect.
        let mut inbound_task = tokio::spawn(async move {
            // Ends on EOF, error, GOAWAY or RST_STREAM.
            while let Ok(Some(frame)) = inbound.message().await {
                match FrameType::try_from(frame.frame_type) {
                    Ok(FrameType::Data) => {
                        if to_handler.write_all(&frame.payload).await.is_err() {
                            break;
                        }
                    }
                    Ok(FrameType::Ping) => {}
                    _ => break,
                }
            }
            let _ = to_handler.shutdown().await;
        });

        // Handler → router. If the router side is gone, keep draining so the
        // handler's writes never block and it can finish and reap its child.
        let mut outbound_task = tokio::spawn(async move {
            let mut buf = vec![0u8; FRAME_BYTES];
            let mut sink = Some(tx);
            loop {
                match from_handler.read(&mut buf).await {
                    Ok(0) | Err(_) => break,
                    Ok(n) => {
                        if let Some(tx) = &sink {
                            let frame = StreamRequest {
                                payload: buf[..n].to_vec(),
                                frame_type: FrameType::Data as i32,
                            };
                            if tx.send(frame).await.is_err() {
                                sink = None;
                            }
                        }
                    }
                }
            }
            // Dropping the sender half-closes the stream after the last frame.
        });

        let _ = handler.await;
        // Give the peer time to read the reply and close; then tear down.
        let _ = tokio::time::timeout(SESSION_LINGER, async {
            let _ = (&mut outbound_task).await;
            let _ = (&mut inbound_task).await;
        })
        .await;
        outbound_task.abort();
        inbound_task.abort();
        self.log
            .debug("session ended", &[("router", json!(router_endpoint))]);
        Ok(())
    }

    async fn router_channel(&self, endpoint: &str) -> Result<Channel, BoxError> {
        let mut routers = self.routers.lock().await;
        if let Some(ch) = routers.get(endpoint) {
            return Ok(ch.clone());
        }
        let ch = self.channel(endpoint).await?;
        routers.insert(endpoint.to_string(), ch.clone());
        Ok(ch)
    }

    async fn channel(&self, endpoint: &str) -> Result<Channel, BoxError> {
        let target = Target::parse(endpoint)?;
        let mut ep = Endpoint::from_shared(target.uri.clone())?
            .connect_timeout(Duration::from_secs(10))
            .tcp_keepalive(Some(Duration::from_secs(30)))
            .http2_keep_alive_interval(Duration::from_secs(30))
            .keep_alive_timeout(Duration::from_secs(20))
            .keep_alive_while_idle(true);
        if target.tls {
            let mut tls = ClientTlsConfig::new().domain_name(target.host.clone());
            tls = match &self.ca {
                // A configured CA pins trust to it, as an exporter config does.
                Some(ca) => tls.ca_certificate(ca.clone()),
                None => tls.with_native_roots(),
            };
            ep = ep.tls_config(tls)?;
        }
        Ok(ep.connect().await?)
    }
}

/// Adds the agent's identity to every controller call, as an exporter does.
#[derive(Clone)]
struct AgentAuth {
    authorization: MetadataValue<tonic::metadata::Ascii>,
    namespace: MetadataValue<tonic::metadata::Ascii>,
    name: MetadataValue<tonic::metadata::Ascii>,
}

impl AgentAuth {
    fn new(token: &str, namespace: &str, name: &str) -> Result<Self, BoxError> {
        Ok(Self {
            authorization: bearer(token)?,
            namespace: namespace.parse()?,
            name: name.parse()?,
        })
    }
}

impl Interceptor for AgentAuth {
    fn call(&mut self, mut req: Request<()>) -> Result<Request<()>, Status> {
        let md = req.metadata_mut();
        md.insert("authorization", self.authorization.clone());
        md.insert("jumpstarter-kind", MetadataValue::from_static("HostAgent"));
        md.insert("jumpstarter-namespace", self.namespace.clone());
        md.insert("jumpstarter-name", self.name.clone());
        Ok(req)
    }
}

fn bearer(token: &str) -> Result<MetadataValue<tonic::metadata::Ascii>, BoxError> {
    let mut v: MetadataValue<tonic::metadata::Ascii> = format!("Bearer {token}").parse()?;
    v.set_sensitive(true);
    Ok(v)
}

fn read_token(path: &std::path::Path) -> Result<String, BoxError> {
    let token = std::fs::read_to_string(path)
        .map_err(|e| format!("read token file {}: {e}", path.display()))?;
    let token = token.trim();
    if token.is_empty() {
        return Err(format!("token file {} is empty", path.display()).into());
    }
    Ok(token.to_string())
}

/// A parsed endpoint.
#[derive(Debug, PartialEq)]
struct Target {
    uri: String,
    host: String,
    tls: bool,
}

impl Target {
    /// `host:port` or `https://host:port` → TLS; `http://host:port` →
    /// plaintext, accepted for loopback hosts only, so a token can never be
    /// sent in clear text across a network.
    fn parse(endpoint: &str) -> Result<Self, String> {
        let (tls, rest) = if let Some(rest) = endpoint.strip_prefix("http://") {
            (false, rest)
        } else if let Some(rest) = endpoint.strip_prefix("https://") {
            (true, rest)
        } else {
            (true, endpoint)
        };
        let rest = rest.trim_end_matches('/');
        let host = if let Some(bracketed) = rest.strip_prefix('[') {
            bracketed
                .split_once(']')
                .map(|(h, _)| h)
                .ok_or_else(|| format!("invalid endpoint: {endpoint}"))?
        } else {
            rest.rsplit_once(':')
                .map(|(h, _)| h)
                .ok_or_else(|| format!("endpoint needs a port: {endpoint}"))?
        };
        if host.is_empty() {
            return Err(format!("invalid endpoint: {endpoint}"));
        }
        if !tls && !matches!(host, "127.0.0.1" | "::1" | "localhost") {
            return Err(format!(
                "plaintext endpoints are only allowed on loopback: {endpoint}"
            ));
        }
        let scheme = if tls { "https" } else { "http" };
        Ok(Self {
            uri: format!("{scheme}://{rest}"),
            host: host.to_string(),
            tls,
        })
    }
}

/// `d` scaled by a factor in [0.5, 1.5), without a random-number crate.
fn jitter(d: Duration) -> Duration {
    let nanos = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|t| t.subsec_nanos())
        .unwrap_or(0);
    let factor = 0.5 + f64::from(nanos % 1000) / 1000.0;
    d.mul_f64(factor)
}

#[cfg(target_os = "macos")]
fn memory_bytes() -> u64 {
    let mut value: u64 = 0;
    let mut len = std::mem::size_of::<u64>();
    let rc = unsafe {
        libc::sysctlbyname(
            c"hw.memsize".as_ptr(),
            (&mut value as *mut u64).cast(),
            &mut len,
            std::ptr::null_mut(),
            0,
        )
    };
    if rc == 0 {
        value
    } else {
        0
    }
}

#[cfg(target_os = "linux")]
fn memory_bytes() -> u64 {
    std::fs::read_to_string("/proc/meminfo")
        .ok()
        .and_then(|s| {
            s.lines()
                .find_map(|l| l.strip_prefix("MemTotal:"))
                .and_then(|v| v.trim().trim_end_matches("kB").trim().parse::<u64>().ok())
        })
        .map(|kib| kib * 1024)
        .unwrap_or(0)
}

#[cfg(not(any(target_os = "macos", target_os = "linux")))]
fn memory_bytes() -> u64 {
    0
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_endpoints() {
        assert_eq!(
            Target::parse("grpc.example.com:443").unwrap(),
            Target {
                uri: "https://grpc.example.com:443".into(),
                host: "grpc.example.com".into(),
                tls: true
            }
        );
        assert_eq!(
            Target::parse("https://grpc.example.com:8082/").unwrap().uri,
            "https://grpc.example.com:8082"
        );
        assert_eq!(Target::parse("[::1]:443").unwrap().host, "::1");
        let plain = Target::parse("http://127.0.0.1:9000").unwrap();
        assert!(!plain.tls);
        assert_eq!(plain.uri, "http://127.0.0.1:9000");
    }

    #[test]
    fn refuses_plaintext_off_loopback_and_bad_endpoints() {
        assert!(Target::parse("http://grpc.example.com:80").is_err());
        assert!(Target::parse("http://10.0.0.1:80").is_err());
        assert!(Target::parse("grpc.example.com").is_err());
        assert!(Target::parse(":443").is_err());
    }

    #[test]
    fn jitter_stays_in_range() {
        let d = Duration::from_secs(10);
        for _ in 0..100 {
            let j = jitter(d);
            assert!(j >= Duration::from_secs(5) && j < Duration::from_secs(15));
        }
    }

    #[test]
    fn reports_memory() {
        assert!(memory_bytes() > 0);
    }

    #[test]
    fn reads_and_trims_token() {
        let dir = tempfile::TempDir::new().unwrap();
        let path = dir.path().join("token");
        std::fs::write(&path, "abc\n").unwrap();
        assert_eq!(read_token(&path).unwrap(), "abc");
        std::fs::write(&path, "\n").unwrap();
        assert!(read_token(&path).is_err());
        assert!(read_token(&dir.path().join("missing")).is_err());
    }
}
