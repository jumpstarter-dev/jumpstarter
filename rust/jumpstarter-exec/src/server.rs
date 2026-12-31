use std::collections::HashSet;
use std::io::{BufRead, BufReader, ErrorKind, Read, Write};
use std::os::unix::net::{UnixListener, UnixStream};
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex};
use std::thread;
use std::time::Duration;

use base64::{engine::general_purpose::STANDARD, Engine as _};
use serde_json::{json, Value};

use crate::log::{io_preview, LogFormat, Logger};
use crate::policy::Policy;
use crate::protocol::{self, ClientMessage, ServerMessage};

extern "C" {
    fn kill(pid: i32, sig: i32) -> i32;
    fn umask(mask: u32) -> u32;
    fn signal(signum: i32, handler: usize) -> usize;
}

const SIGTERM: i32 = 15;

/// Set by the SIGTERM handler; the accept loop in `serve_with` polls it.
static TERM_REQUESTED: AtomicBool = AtomicBool::new(false);

extern "C" fn on_sigterm(_signum: i32) {
    // Only an atomic store: anything more is not async-signal-safe.
    TERM_REQUESTED.store(true, Ordering::SeqCst);
}

/// Make SIGTERM shut `serve` down the way a Shutdown request does.
///
/// In a container `serve` is PID 1, and the kernel discards any signal PID 1
/// has no handler for. Without this, kubelet's SIGTERM did nothing: every Pod
/// waited out its termination grace period (30s by default) until the SIGKILL,
/// which also skipped signalling Exec children (QEMU) and removing the socket.
///
/// Process-wide, so the binary installs it rather than `serve_with`, which
/// tests run inside their own process.
pub fn handle_sigterm() {
    // SAFETY: on_sigterm only performs an atomic store.
    unsafe {
        signal(SIGTERM, on_sigterm as extern "C" fn(i32) as usize);
    }
}

/// Options for `serve`.
#[derive(Clone, Debug)]
pub struct ServeOptions {
    pub debug: bool,
    pub log_format: LogFormat,
    /// Persistent JEP-0013 correlation fields (exporter, namespace, …).
    pub log_fields: std::collections::BTreeMap<String, String>,
}

impl Default for ServeOptions {
    fn default() -> Self {
        Self {
            debug: false,
            // JSON by default so container logs align with JEP-0013 /
            // controller zap / exporter structlog output.
            log_format: LogFormat::Json,
            log_fields: std::collections::BTreeMap::new(),
        }
    }
}

/// Shared lifecycle for Shutdown vs Exec: shutdown flag and in-flight
/// child PIDs share one mutex so a concurrent Exec cannot register a
/// child after Shutdown has snapshotted (and orphan it without SIGTERM).
struct Lifecycle {
    shutdown: bool,
    children: HashSet<u32>,
}

/// Child registry shared by every connection of one server process.
pub struct RuntimeState {
    lifecycle: Mutex<Lifecycle>,
}

impl Default for RuntimeState {
    fn default() -> Self {
        Self::new()
    }
}

impl RuntimeState {
    pub fn new() -> Self {
        Self {
            lifecycle: Mutex::new(Lifecycle {
                shutdown: false,
                children: HashSet::new(),
            }),
        }
    }

    fn is_shutdown(&self) -> bool {
        self.lifecycle.lock().unwrap().shutdown
    }

    /// Mark shutdown and return PIDs that need SIGTERM.
    fn begin_shutdown(&self) -> Vec<u32> {
        let mut life = self.lifecycle.lock().unwrap();
        life.shutdown = true;
        life.children.iter().copied().collect()
    }

    /// Register a newly spawned Exec child, or reject it if shutdown already
    /// started (caller must terminate/reap the child).
    fn register_child(&self, pid: u32) -> bool {
        let mut life = self.lifecycle.lock().unwrap();
        if life.shutdown {
            return false;
        }
        life.children.insert(pid);
        true
    }

    fn unregister_child(&self, pid: u32) {
        self.lifecycle.lock().unwrap().children.remove(&pid);
    }

    pub fn child_pids(&self) -> Vec<u32> {
        self.lifecycle
            .lock()
            .unwrap()
            .children
            .iter()
            .copied()
            .collect()
    }
}

/// Listen on `socket_path` with default options (JSON logs, debug off).
pub fn serve(socket_path: &str) -> std::io::Result<()> {
    serve_with(socket_path, ServeOptions::default())
}

/// Bind a Unix listener that is world-accessible (mode 0o666) the instant it
/// appears at `socket_path`, with no window where it exists at another mode.
/// Binds on a private temp path in the same directory, chmods it there, then
/// publishes it at `socket_path` via `hard_link` — see the comment in
/// `serve_with` for why this avoids `umask()`.
///
/// `hard_link` (not `rename`) is deliberate: `rename` atomically *replaces*
/// an existing destination, so two `serve` processes racing to start on the
/// same path could both publish successfully, with the loser's rename
/// silently orphaning the winner's listener (still running, but no longer
/// reachable through socket_path). `hard_link` fails with `AlreadyExists`
/// instead of clobbering, so the loser gets a clean "already listening"
/// error and the winner's listener is never displaced.
fn bind_listen_socket(socket_path: &str) -> std::io::Result<UnixListener> {
    let tmp_path = format!("{socket_path}.tmp-{}", std::process::id());
    let result = (|| {
        let listener = UnixListener::bind(&tmp_path)?;
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            std::fs::set_permissions(&tmp_path, std::fs::Permissions::from_mode(0o666))?;
        }
        listener.set_nonblocking(true)?;
        match std::fs::hard_link(&tmp_path, socket_path) {
            Ok(()) => Ok(listener),
            Err(e) if e.kind() == ErrorKind::AlreadyExists => Err(std::io::Error::other(format!(
                "another server is already listening on {socket_path}"
            ))),
            Err(e) => Err(e),
        }
    })();
    let _ = std::fs::remove_file(&tmp_path);
    result
}

/// Listen on `socket_path` with the given options.
pub fn serve_with(socket_path: &str, opts: ServeOptions) -> std::io::Result<()> {
    let log = Arc::new(Logger::new(opts.log_format, opts.debug, opts.log_fields));
    let state = Arc::new(RuntimeState::new());

    // Shared-volume sidecar pattern: the exporter often runs as a different
    // UID than this process (e.g. runtime root + exporter 65532). The listen
    // socket must be born at exactly 0o666 (cross-UID accessible, not
    // executable) with no window where it exists at any other mode, so we
    // bind on a private temp path, chmod it there, then atomically rename
    // onto socket_path. This deliberately avoids umask(): umask is
    // process-global, not per-thread, so temporarily narrowing it around
    // bind() would corrupt file/dir permissions created by any other thread
    // sharing this process in that window (e.g. concurrent in-process tests
    // calling serve() alongside unrelated TempDir::new() calls).
    if std::path::Path::new(socket_path).exists() {
        if UnixStream::connect(socket_path).is_ok() {
            return Err(std::io::Error::other(format!(
                "another server is already listening on {socket_path}"
            )));
        }
        std::fs::remove_file(socket_path)?;
    }
    let listener = bind_listen_socket(socket_path)?;

    // Clear umask once, permanently, for the rest of this process's life, so
    // Exec children (QEMU) create QMP/serial/VNC sockets with mode 0o777.
    // Safe to leave cleared for good: this process is a dedicated
    // single-purpose sidecar, so no unrelated thread depends on the ambient
    // umask after this point.
    #[cfg(unix)]
    unsafe {
        umask(0);
    }
    log.info(
        "listening",
        &[("socket", json!(socket_path)), ("debug", json!(opts.debug))],
    );

    while !state.is_shutdown() {
        if TERM_REQUESTED.load(Ordering::SeqCst) {
            log.info("SIGTERM received, shutting down", &[]);
            // Refuses new Exec children; the running ones are signalled
            // below, as for a Shutdown request.
            let _ = state.begin_shutdown();
            break;
        }
        match listener.accept() {
            Ok((s, _)) => {
                // The listener is non-blocking so the loop can notice
                // shutdown. On macOS and the BSDs an accepted socket inherits
                // O_NONBLOCK (Linux does not), and the handler's blocking
                // reads would then fail at once with WouldBlock, which reads
                // as a client disconnect and SIGTERMs the child.
                if let Err(e) = s.set_nonblocking(false) {
                    log.error("accept error", &[("error", json!(e.to_string()))]);
                    continue;
                }
                let log = Arc::clone(&log);
                let state = Arc::clone(&state);
                let mode = Mode::Serve {
                    socket_path: socket_path.to_string(),
                };
                thread::spawn(move || {
                    if let Err(e) = handle_connection(s, Arc::clone(&log), &mode, state) {
                        log.error("connection error", &[("error", json!(e.to_string()))]);
                    }
                });
            }
            Err(e) if e.kind() == ErrorKind::WouldBlock => {
                thread::sleep(Duration::from_millis(50));
            }
            Err(e) => log.error("accept error", &[("error", json!(e.to_string()))]),
        }
    }

    // Best-effort: signal any remaining Exec children and give their
    // handler threads a moment to wait()/reap before we return.
    let leftover = state.child_pids();
    for &pid in &leftover {
        unsafe {
            kill(pid as i32, 15);
        }
    }
    if !leftover.is_empty() {
        thread::sleep(Duration::from_millis(200));
    }

    let _ = std::fs::remove_file(socket_path);
    log.info("shutdown complete", &[]);
    Ok(())
}

/// What a connection may ask for.
#[derive(Clone)]
pub enum Mode {
    /// `serve` on a Unix socket: `Exec` and `Shutdown`, unrestricted.
    Serve { socket_path: String },
    /// A `connect` session (JEP-0021): `Exec` and file operations under the
    /// host policy. `Shutdown` is refused: the cluster cannot stop the agent.
    Session(Arc<Policy>),
}

/// Serve one `connect` session on `stream`, with the same handler `serve`
/// uses for a socket connection.
pub fn handle_session(
    stream: UnixStream,
    log: Arc<Logger>,
    policy: Arc<Policy>,
    state: Arc<RuntimeState>,
) -> std::io::Result<()> {
    handle_connection(stream, log, &Mode::Session(policy), state)
}

fn handle_connection(
    stream: UnixStream,
    log: Arc<Logger>,
    mode: &Mode,
    state: Arc<RuntimeState>,
) -> std::io::Result<()> {
    let reader = BufReader::new(stream.try_clone()?);
    let writer: Arc<Mutex<UnixStream>> = Arc::new(Mutex::new(stream));
    let mut lines = reader.lines();

    let first_line = lines
        .next()
        .ok_or_else(|| io_err("client disconnected before sending a request"))??;

    let msg: ClientMessage =
        serde_json::from_str(&first_line).map_err(|e| io_err(&format!("invalid message: {e}")))?;

    let policy = match mode {
        Mode::Serve { socket_path } => {
            return handle_serve_request(msg, socket_path, lines, writer, log, state)
        }
        Mode::Session(policy) => policy,
    };
    match msg {
        ClientMessage::Shutdown => {
            log.info("shutdown refused in connect mode", &[]);
            send(
                &writer,
                &ServerMessage::error_kind(
                    protocol::ErrorKind::Denied,
                    "shutdown is not allowed in connect mode",
                ),
            )
        }
        ClientMessage::Exec { argv, env, cwd } => {
            match policy.check_exec(&argv, &env, cwd.as_deref()) {
                Ok(dir) => {
                    let dir = dir.to_string_lossy().into_owned();
                    handle_exec(argv, env, Some(dir), lines, writer, log, state)
                }
                Err(denied) => {
                    log.info(
                        "exec denied",
                        &[("argv", json!(argv)), ("reason", json!(denied.0))],
                    );
                    send(
                        &writer,
                        &ServerMessage::error_kind(protocol::ErrorKind::Denied, denied.0),
                    )
                }
            }
        }
        ClientMessage::ReadFile { .. }
        | ClientMessage::WriteFile { .. }
        | ClientMessage::RemoveFile { .. }
        | ClientMessage::RemoveAll { .. }
        | ClientMessage::MkdirAll { .. } => {
            let reply = file_op(msg, policy, &log);
            send(&writer, &reply)
        }
        _ => Err(io_err("first message must be Exec or a file operation")),
    }
}

/// A `serve` connection: exactly what it has always done, plus an
/// `unsupported` error for the file operations it does not offer.
fn handle_serve_request(
    msg: ClientMessage,
    socket_path: &str,
    lines: std::io::Lines<BufReader<UnixStream>>,
    writer: Arc<Mutex<UnixStream>>,
    log: Arc<Logger>,
    state: Arc<RuntimeState>,
) -> std::io::Result<()> {
    match msg {
        ClientMessage::Shutdown => {
            log.info("shutdown requested", &[("socket", json!(socket_path))]);
            // Acknowledge before stopping the accept loop so the client
            // observes success. Do not process::exit — that skips Drop
            // and can leave Exec children as zombies when we are PID 1.
            send(&writer, &ServerMessage::Exit { code: Some(0) })?;
            drop(writer);
            let _ = std::fs::remove_file(socket_path);
            // Mark shutdown under the same lock used for child registration,
            // then SIGTERM the snapshotted PIDs.
            let pids = state.begin_shutdown();
            for pid in pids {
                unsafe {
                    kill(pid as i32, 15);
                }
            }
            Ok(())
        }
        ClientMessage::Exec { argv, env, cwd } => {
            handle_exec(argv, env, cwd, lines, writer, log, state)
        }
        ClientMessage::ReadFile { .. }
        | ClientMessage::WriteFile { .. }
        | ClientMessage::RemoveFile { .. }
        | ClientMessage::RemoveAll { .. }
        | ClientMessage::MkdirAll { .. } => send(
            &writer,
            &ServerMessage::error_kind(
                protocol::ErrorKind::Unsupported,
                "file operations are only available in connect mode",
            ),
        ),
        _ => Err(io_err("first message must be Exec or Shutdown")),
    }
}

/// Largest file `ReadFile` returns. The provisioner reads configs and unit
/// files, not disk images.
const MAX_READ_BYTES: u64 = 16 * 1024 * 1024;

/// Default mode for `WriteFile`: configs carry tokens.
const DEFAULT_FILE_MODE: u32 = 0o600;

/// Run one file operation under `policy` and return its reply.
fn file_op(msg: ClientMessage, policy: &Policy, log: &Logger) -> ServerMessage {
    use std::fs;

    let denied =
        |d: crate::policy::Denied| ServerMessage::error_kind(protocol::ErrorKind::Denied, d.0);
    let io_error = |op: &str, path: &str, e: std::io::Error| {
        let kind = (e.kind() == ErrorKind::NotFound).then_some(protocol::ErrorKind::NotFound);
        ServerMessage::Error {
            message: format!("{op} {path}: {e}"),
            kind,
        }
    };

    match msg {
        ClientMessage::ReadFile { path } => {
            let p = match policy.resolve(&path) {
                Ok(p) => p,
                Err(d) => return denied(d),
            };
            match fs::metadata(&p) {
                Ok(md) if md.is_dir() => {
                    ServerMessage::error(format!("read {path}: is a directory"))
                }
                Ok(md) if md.len() > MAX_READ_BYTES => {
                    ServerMessage::error(format!("read {path}: larger than {MAX_READ_BYTES} bytes"))
                }
                Ok(_) => match fs::read(&p) {
                    Ok(bytes) => ServerMessage::FileData {
                        data: STANDARD.encode(bytes),
                    },
                    Err(e) => io_error("read", &path, e),
                },
                Err(e) => io_error("read", &path, e),
            }
        }
        ClientMessage::WriteFile { path, data, mode } => {
            let p = match policy.resolve_below(&path) {
                Ok(p) => p,
                Err(d) => return denied(d),
            };
            let bytes = match STANDARD.decode(&data) {
                Ok(b) => b,
                Err(e) => return ServerMessage::error(format!("write {path}: bad base64: {e}")),
            };
            let mode = mode.unwrap_or(DEFAULT_FILE_MODE) & 0o777;
            match write_atomic(&p, &bytes, mode) {
                Ok(()) => {
                    log.info(
                        "file written",
                        &[("path", json!(path)), ("bytes", json!(bytes.len()))],
                    );
                    ServerMessage::Done
                }
                Err(e) => io_error("write", &path, e),
            }
        }
        ClientMessage::RemoveFile { path } => {
            let p = match policy.resolve_below(&path) {
                Ok(p) => p,
                Err(d) => return denied(d),
            };
            let result = match fs::symlink_metadata(&p) {
                Err(e) if e.kind() == ErrorKind::NotFound => Ok(()),
                Err(e) => Err(e),
                Ok(md) if md.is_dir() => fs::remove_dir(&p),
                Ok(_) => fs::remove_file(&p),
            };
            match result {
                Ok(()) => {
                    log.info("file removed", &[("path", json!(path))]);
                    ServerMessage::Done
                }
                Err(e) => io_error("remove", &path, e),
            }
        }
        ClientMessage::RemoveAll { path } => {
            let p = match policy.resolve_below(&path) {
                Ok(p) => p,
                Err(d) => return denied(d),
            };
            // remove_dir_all does not follow symlinks inside the tree.
            let result = match fs::symlink_metadata(&p) {
                Err(e) if e.kind() == ErrorKind::NotFound => Ok(()),
                Err(e) => Err(e),
                Ok(md) if md.is_dir() => fs::remove_dir_all(&p),
                Ok(_) => fs::remove_file(&p),
            };
            match result {
                Ok(()) => {
                    log.info("tree removed", &[("path", json!(path))]);
                    ServerMessage::Done
                }
                Err(e) => io_error("remove", &path, e),
            }
        }
        ClientMessage::MkdirAll { path } => {
            let p = match policy.resolve(&path) {
                Ok(p) => p,
                Err(d) => return denied(d),
            };
            match fs::create_dir_all(&p) {
                Ok(()) => ServerMessage::Done,
                Err(e) => io_error("mkdir", &path, e),
            }
        }
        _ => ServerMessage::error("not a file operation"),
    }
}

/// Write `bytes` to `path` with `mode`, creating parent directories, by
/// writing a temporary file in the same directory and renaming it over
/// `path`. A reader never sees a half-written file, and a symlink at `path`
/// is replaced rather than followed.
fn write_atomic(path: &std::path::Path, bytes: &[u8], mode: u32) -> std::io::Result<()> {
    use std::fs;
    use std::os::unix::fs::{OpenOptionsExt, PermissionsExt};
    use std::sync::atomic::AtomicU64;

    static COUNTER: AtomicU64 = AtomicU64::new(0);

    let dir = path
        .parent()
        .ok_or_else(|| io_err("path has no parent directory"))?;
    fs::create_dir_all(dir)?;
    let name = path
        .file_name()
        .ok_or_else(|| io_err("path has no file name"))?
        .to_string_lossy();
    let tmp = dir.join(format!(
        ".{name}.tmp-{}-{}",
        std::process::id(),
        COUNTER.fetch_add(1, Ordering::Relaxed)
    ));
    let result = (|| {
        let mut f = fs::OpenOptions::new()
            .write(true)
            .create_new(true)
            .mode(mode)
            .open(&tmp)?;
        f.write_all(bytes)?;
        // The process umask may have narrowed the create mode.
        f.set_permissions(fs::Permissions::from_mode(mode))?;
        f.sync_all()?;
        fs::rename(&tmp, path)
    })();
    if result.is_err() {
        let _ = fs::remove_file(&tmp);
    }
    result
}

fn terminate_child(mut child: Child) {
    let pid = child.id();
    unsafe {
        kill(pid as i32, 15);
    }
    let _ = child.wait();
}

fn handle_exec(
    argv: Vec<String>,
    env: Vec<(String, String)>,
    cwd: Option<String>,
    lines: std::io::Lines<BufReader<UnixStream>>,
    writer: Arc<Mutex<UnixStream>>,
    log: Arc<Logger>,
    state: Arc<RuntimeState>,
) -> std::io::Result<()> {
    if argv.is_empty() {
        send(&writer, &ServerMessage::error("empty argv"))?;
        return Err(io_err("empty argv"));
    }

    log.debug(
        "exec request",
        &[
            ("argv", json!(argv)),
            ("cwd", json!(cwd)),
            ("env_count", json!(env.len())),
        ],
    );

    let mut cmd = Command::new(&argv[0]);
    cmd.args(&argv[1..])
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());

    for (k, v) in &env {
        cmd.env(k, v);
    }
    if let Some(ref dir) = cwd {
        cmd.current_dir(dir);
    }

    let mut child = cmd.spawn().map_err(|e| {
        log.error(
            "spawn failed",
            &[("argv", json!(argv)), ("error", json!(e.to_string()))],
        );
        let msg = format!("spawn failed: {e}");
        let _ = send(&writer, &ServerMessage::error(msg.clone()));
        io_err(&msg)
    })?;

    let pid = child.id();
    if !state.register_child(pid) {
        // Shutdown won the race: do not leave an untracked child running.
        log.info(
            "exec rejected: server shutting down",
            &[("pid", json!(pid)), ("argv", json!(argv))],
        );
        terminate_child(child);
        let msg = "server is shutting down".to_string();
        let _ = send(&writer, &ServerMessage::error(msg.clone()));
        return Err(io_err(&msg));
    }
    log.info(
        "exec started",
        &[("pid", json!(pid)), ("argv", json!(argv))],
    );
    send(&writer, &ServerMessage::Started { pid })?;

    let child_stdin = child.stdin.take();
    let child_stdout = child.stdout.take().unwrap();
    let child_stderr = child.stderr.take().unwrap();

    let w = Arc::clone(&writer);
    let log_out = Arc::clone(&log);
    let stdout_handle = thread::spawn(move || {
        forward_output(child_stdout, &w, false, log_out.as_ref(), pid);
    });

    let w = Arc::clone(&writer);
    let log_err = Arc::clone(&log);
    let stderr_handle = thread::spawn(move || {
        forward_output(child_stderr, &w, true, log_err.as_ref(), pid);
    });

    let child_stdin = Arc::new(Mutex::new(child_stdin));
    let stdin_ref = Arc::clone(&child_stdin);
    let log_in = Arc::clone(&log);
    let reaped = Arc::new(AtomicBool::new(false));
    let reaped_ref = Arc::clone(&reaped);
    let _reader_handle = thread::spawn(move || {
        for line in lines {
            let line = match line {
                Ok(l) => l,
                Err(_) => break,
            };
            let msg: ClientMessage = match serde_json::from_str(&line) {
                Ok(m) => m,
                Err(_) => continue,
            };
            match msg {
                ClientMessage::Stdin { data } => {
                    if let Ok(bytes) = STANDARD.decode(&data) {
                        log_in.debug(
                            "stdin",
                            &[
                                ("pid", json!(pid)),
                                ("bytes", json!(bytes.len())),
                                ("preview", json!(io_preview(&bytes))),
                            ],
                        );
                        if let Some(ref mut w) = *stdin_ref.lock().unwrap() {
                            let _ = w.write_all(&bytes);
                            let _ = w.flush();
                        }
                    }
                }
                ClientMessage::StdinClose => {
                    log_in.debug("stdin closed", &[("pid", json!(pid))]);
                    *stdin_ref.lock().unwrap() = None;
                }
                ClientMessage::Signal { signal } => {
                    if reaped_ref.load(Ordering::Acquire) {
                        break;
                    }
                    log_in.debug("signal", &[("pid", json!(pid)), ("signal", json!(signal))]);
                    unsafe { kill(pid as i32, signal) };
                }
                _ => {}
            }
        }
        if !reaped_ref.load(Ordering::Acquire) {
            unsafe { kill(pid as i32, 15) }; // SIGTERM on client disconnect
        }
    });

    let status = child.wait()?;
    reaped.store(true, Ordering::Release);
    state.unregister_child(pid);

    let _ = stdout_handle.join();
    let _ = stderr_handle.join();

    let code = status.code();
    let mut fields: Vec<(&str, Value)> = vec![("pid", json!(pid)), ("exit_code", json!(code))];
    if !status.success() {
        fields.push(("success", json!(false)));
    }
    log.info("exec finished", &fields);

    let _ = send(&writer, &ServerMessage::Exit { code });

    Ok(())
}

fn forward_output(
    mut source: impl Read,
    writer: &Mutex<UnixStream>,
    is_stderr: bool,
    log: &Logger,
    pid: u32,
) {
    let stream = if is_stderr { "stderr" } else { "stdout" };
    let mut buf = [0u8; 4096];
    loop {
        match source.read(&mut buf) {
            Ok(0) => break,
            Ok(n) => {
                let chunk = &buf[..n];
                log.debug(
                    stream,
                    &[
                        ("pid", json!(pid)),
                        ("bytes", json!(n)),
                        ("preview", json!(io_preview(chunk))),
                    ],
                );
                let data = STANDARD.encode(chunk);
                let msg = if is_stderr {
                    ServerMessage::Stderr { data }
                } else {
                    ServerMessage::Stdout { data }
                };
                if send(writer, &msg).is_err() {
                    break;
                }
            }
            Err(ref e) if e.kind() == ErrorKind::Interrupted => continue,
            Err(_) => break,
        }
    }
}

fn send(writer: &Mutex<UnixStream>, msg: &ServerMessage) -> std::io::Result<()> {
    let mut buf = serde_json::to_vec(msg)?;
    buf.push(b'\n');
    writer.lock().unwrap().write_all(&buf)
}

fn io_err(msg: &str) -> std::io::Error {
    std::io::Error::other(msg)
}
