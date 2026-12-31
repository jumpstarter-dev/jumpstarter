use std::io::{BufRead, BufReader, Write};
use std::os::unix::net::UnixStream;
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::thread;
use std::time::Duration;

use base64::{engine::general_purpose::STANDARD, Engine as _};
use jumpstarter_exec::protocol::{ClientMessage, ServerMessage};
use jumpstarter_exec::server;
use tempfile::TempDir;

/// The `jumpstarter-exec` binary Cargo built for this test run.
fn binary_path() -> PathBuf {
    PathBuf::from(env!("CARGO_BIN_EXE_jumpstarter-exec"))
}

/// Wait (up to 10s) for the server's listening socket to appear.
///
/// The socket file is created synchronously by `UnixListener::bind`, so its
/// presence is the readiness signal. If the server *process* dies before
/// binding (spawn failure, panic, bind error), polling the file alone would
/// block for the full deadline and then report a bare "never appeared" with no
/// cause. So we also poll the child: on early exit, drain its stderr and fail
/// immediately with the exit status and logs.
fn wait_for_socket(sock: &std::path::Path, child: &mut Child) {
    let deadline = std::time::Instant::now() + Duration::from_secs(10);
    while !sock.exists() {
        if let Some(status) = child.try_wait().expect("poll server process") {
            let mut stderr = String::new();
            if let Some(mut err) = child.stderr.take() {
                use std::io::Read;
                err.read_to_string(&mut stderr).ok();
            }
            panic!(
                "server process exited early ({status}) before creating socket {}; stderr:\n{stderr}",
                sock.display()
            );
        }
        assert!(
            std::time::Instant::now() < deadline,
            "server socket never appeared at {}",
            sock.display()
        );
        thread::sleep(Duration::from_millis(20));
    }
}

/// Start `jumpstarter-exec serve` as a real subprocess, returning the
/// child handle, the temp dir (whose lifetime keeps the socket alive),
/// and the socket path.
fn start_server_process() -> (Child, TempDir, String) {
    let dir = TempDir::new().unwrap();
    let sock = dir.path().join("e2e.sock");
    let path = sock.to_str().unwrap().to_string();

    let mut child = Command::new(binary_path())
        .args(["serve", "--socket", &path])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::piped())
        .spawn()
        .expect("failed to spawn jumpstarter-exec serve");

    // Wait for the socket to appear.
    wait_for_socket(&sock, &mut child);

    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        let mode = std::fs::metadata(&sock)
            .expect("stat socket")
            .permissions()
            .mode()
            & 0o777;
        assert_eq!(
            mode, 0o666,
            "listen socket must be world-accessible for cross-UID sidecar peers, got {mode:#o}"
        );
    }

    (child, dir, path)
}

/// Run `jumpstarter-exec exec` as a subprocess and return (stdout, stderr, exit code).
fn run_exec(socket: &str, cmd: &[&str], stdin_data: Option<&[u8]>) -> (String, String, i32) {
    let mut args = vec!["exec", "--socket", socket, "--"];
    args.extend_from_slice(cmd);

    let mut child = Command::new(binary_path())
        .args(&args)
        .stdin(if stdin_data.is_some() {
            Stdio::piped()
        } else {
            Stdio::null()
        })
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .expect("failed to spawn jumpstarter-exec exec");

    if let Some(data) = stdin_data {
        let mut child_stdin = child.stdin.take().unwrap();
        child_stdin.write_all(data).ok();
        drop(child_stdin);
    }

    let output = child.wait_with_output().expect("exec wait failed");
    let stdout = String::from_utf8_lossy(&output.stdout).to_string();
    let stderr = String::from_utf8_lossy(&output.stderr).to_string();
    let code = output.status.code().unwrap_or(1);
    (stdout, stderr, code)
}

// ---------- In-process server tests (NDJSON protocol level) ----------

fn start_server() -> (TempDir, String) {
    let dir = TempDir::new().unwrap();
    let sock = dir.path().join("test.sock");
    let path = sock.to_str().unwrap().to_string();
    let p = path.clone();
    // Propagate the serve() result (and thread panics) back so a bind failure
    // is reported immediately instead of masquerading as a socket-wait timeout.
    let (tx, rx) = std::sync::mpsc::channel();
    thread::spawn(move || {
        let _ = tx.send(server::serve(&p));
    });
    // Wait until the server thread has bound (the socket file appears) rather
    // than assuming a fixed delay is enough — a blind sleep flakes under CPU
    // starvation, where the thread may not reach bind() in time.
    let deadline = std::time::Instant::now() + Duration::from_secs(10);
    while !sock.exists() {
        match rx.try_recv() {
            // serve() returned an error before binding (e.g. bind failed).
            Ok(Err(e)) => panic!("in-process server failed to start: {e}"),
            // serve() only returns Ok on shutdown; before the socket exists
            // that means it exited without ever binding.
            Ok(Ok(())) => panic!(
                "in-process server exited before binding socket {}",
                sock.display()
            ),
            // Sender dropped without sending: the serve thread panicked.
            Err(std::sync::mpsc::TryRecvError::Disconnected) => panic!(
                "in-process server thread panicked before binding socket {}",
                sock.display()
            ),
            // Still starting up.
            Err(std::sync::mpsc::TryRecvError::Empty) => {}
        }
        assert!(
            std::time::Instant::now() < deadline,
            "in-process server socket never appeared at {}",
            sock.display()
        );
        thread::sleep(Duration::from_millis(10));
    }
    (dir, path)
}

fn send(stream: &mut UnixStream, msg: &ClientMessage) {
    let mut buf = serde_json::to_vec(msg).unwrap();
    buf.push(b'\n');
    stream.write_all(&buf).unwrap();
}

fn read_messages(reader: &mut impl BufRead) -> Vec<ServerMessage> {
    let mut msgs = Vec::new();
    let mut line = String::new();
    loop {
        line.clear();
        match reader.read_line(&mut line) {
            Ok(0) => break,
            Ok(_) => {
                let msg: ServerMessage = serde_json::from_str(line.trim()).unwrap();
                let is_terminal = matches!(
                    msg,
                    ServerMessage::Exit { .. }
                        | ServerMessage::Error { .. }
                        | ServerMessage::FileData { .. }
                        | ServerMessage::Done
                );
                msgs.push(msg);
                if is_terminal {
                    break;
                }
            }
            Err(_) => break,
        }
    }
    msgs
}

fn collect_stdout(msgs: &[ServerMessage]) -> String {
    let mut out = Vec::new();
    for msg in msgs {
        if let ServerMessage::Stdout { data } = msg {
            out.extend(STANDARD.decode(data).unwrap());
        }
    }
    String::from_utf8(out).unwrap()
}

fn collect_stderr(msgs: &[ServerMessage]) -> String {
    let mut out = Vec::new();
    for msg in msgs {
        if let ServerMessage::Stderr { data } = msg {
            out.extend(STANDARD.decode(data).unwrap());
        }
    }
    String::from_utf8(out).unwrap()
}

fn find_exit_code(msgs: &[ServerMessage]) -> Option<i32> {
    for msg in msgs {
        if let ServerMessage::Exit { code } = msg {
            return *code;
        }
    }
    None
}

#[test]
fn echo_stdout_and_exit_code() {
    let (_dir, path) = start_server();
    let stream = UnixStream::connect(&path).unwrap();
    let mut writer = stream.try_clone().unwrap();
    let mut reader = BufReader::new(stream);

    send(
        &mut writer,
        &ClientMessage::Exec {
            argv: vec!["echo".into(), "hello world".into()],
            env: vec![],
            cwd: None,
        },
    );

    let msgs = read_messages(&mut reader);
    assert!(matches!(msgs.first(), Some(ServerMessage::Started { .. })));
    assert_eq!(collect_stdout(&msgs).trim(), "hello world");
    assert_eq!(find_exit_code(&msgs), Some(0));
}

#[test]
fn stderr_forwarding() {
    let (_dir, path) = start_server();
    let stream = UnixStream::connect(&path).unwrap();
    let mut writer = stream.try_clone().unwrap();
    let mut reader = BufReader::new(stream);

    send(
        &mut writer,
        &ClientMessage::Exec {
            argv: vec!["sh".into(), "-c".into(), "echo err >&2".into()],
            env: vec![],
            cwd: None,
        },
    );

    let msgs = read_messages(&mut reader);
    assert_eq!(collect_stderr(&msgs).trim(), "err");
    assert_eq!(find_exit_code(&msgs), Some(0));
}

#[test]
fn nonzero_exit_code() {
    let (_dir, path) = start_server();
    let stream = UnixStream::connect(&path).unwrap();
    let mut writer = stream.try_clone().unwrap();
    let mut reader = BufReader::new(stream);

    send(
        &mut writer,
        &ClientMessage::Exec {
            argv: vec!["sh".into(), "-c".into(), "exit 42".into()],
            env: vec![],
            cwd: None,
        },
    );

    let msgs = read_messages(&mut reader);
    assert_eq!(find_exit_code(&msgs), Some(42));
}

#[test]
fn env_vars_passed_to_child() {
    let (_dir, path) = start_server();
    let stream = UnixStream::connect(&path).unwrap();
    let mut writer = stream.try_clone().unwrap();
    let mut reader = BufReader::new(stream);

    send(
        &mut writer,
        &ClientMessage::Exec {
            argv: vec!["sh".into(), "-c".into(), "echo $MY_VAR".into()],
            env: vec![("MY_VAR".into(), "test_value".into())],
            cwd: None,
        },
    );

    let msgs = read_messages(&mut reader);
    assert_eq!(collect_stdout(&msgs).trim(), "test_value");
}

#[test]
fn cwd_passed_to_child() {
    let (_dir, path) = start_server();
    let stream = UnixStream::connect(&path).unwrap();
    let mut writer = stream.try_clone().unwrap();
    let mut reader = BufReader::new(stream);

    send(
        &mut writer,
        &ClientMessage::Exec {
            argv: vec!["pwd".into()],
            env: vec![],
            cwd: Some("/tmp".into()),
        },
    );

    let msgs = read_messages(&mut reader);
    // `pwd` prints the physical path; /tmp is a symlink on macOS.
    let expected = std::fs::canonicalize("/tmp").unwrap();
    assert_eq!(
        std::fs::canonicalize(collect_stdout(&msgs).trim()).unwrap(),
        expected
    );
}

#[test]
fn stdin_forwarding() {
    let (_dir, path) = start_server();
    let stream = UnixStream::connect(&path).unwrap();
    let mut writer = stream.try_clone().unwrap();
    let mut reader = BufReader::new(stream);

    send(
        &mut writer,
        &ClientMessage::Exec {
            argv: vec!["cat".into()],
            env: vec![],
            cwd: None,
        },
    );

    // Wait for Started before feeding stdin.
    let mut line = String::new();
    reader.read_line(&mut line).unwrap();
    let started: ServerMessage = serde_json::from_str(line.trim()).unwrap();
    assert!(matches!(started, ServerMessage::Started { .. }));

    let payload = STANDARD.encode(b"from stdin\n");
    send(&mut writer, &ClientMessage::Stdin { data: payload });
    send(&mut writer, &ClientMessage::StdinClose);

    let msgs = read_messages(&mut reader);
    assert_eq!(collect_stdout(&msgs).trim(), "from stdin");
    assert_eq!(find_exit_code(&msgs), Some(0));
}

#[test]
fn signal_kills_child() {
    let (_dir, path) = start_server();
    let stream = UnixStream::connect(&path).unwrap();
    let mut writer = stream.try_clone().unwrap();
    let mut reader = BufReader::new(stream);

    send(
        &mut writer,
        &ClientMessage::Exec {
            argv: vec!["sleep".into(), "60".into()],
            env: vec![],
            cwd: None,
        },
    );

    let mut line = String::new();
    reader.read_line(&mut line).unwrap();
    let started: ServerMessage = serde_json::from_str(line.trim()).unwrap();
    assert!(matches!(started, ServerMessage::Started { .. }));

    // SIGTERM (15)
    send(&mut writer, &ClientMessage::Signal { signal: 15 });

    let msgs = read_messages(&mut reader);
    let exit = msgs
        .iter()
        .find(|m| matches!(m, ServerMessage::Exit { .. }));
    assert!(exit.is_some(), "expected Exit message after signal");
}

#[test]
fn spawn_nonexistent_command() {
    let (_dir, path) = start_server();
    let stream = UnixStream::connect(&path).unwrap();
    let mut writer = stream.try_clone().unwrap();
    let mut reader = BufReader::new(stream);

    send(
        &mut writer,
        &ClientMessage::Exec {
            argv: vec!["/no/such/binary".into()],
            env: vec![],
            cwd: None,
        },
    );

    let msgs = read_messages(&mut reader);
    let has_error = msgs
        .iter()
        .any(|m| matches!(m, ServerMessage::Error { .. }));
    assert!(has_error, "expected Error for nonexistent binary");
}

#[test]
fn empty_argv_rejected() {
    let (_dir, path) = start_server();
    let stream = UnixStream::connect(&path).unwrap();
    let mut writer = stream.try_clone().unwrap();
    let mut reader = BufReader::new(stream);

    send(
        &mut writer,
        &ClientMessage::Exec {
            argv: vec![],
            env: vec![],
            cwd: None,
        },
    );

    let msgs = read_messages(&mut reader);
    let has_error = msgs.iter().any(
        |m| matches!(m, ServerMessage::Error { message, .. } if message.contains("empty argv")),
    );
    assert!(has_error, "expected Error for empty argv");
}

#[test]
fn concurrent_connections() {
    let (_dir, path) = start_server();
    let mut handles = Vec::new();

    for i in 0..5 {
        let p = path.clone();
        handles.push(thread::spawn(move || {
            let stream = UnixStream::connect(&p).unwrap();
            let mut writer = stream.try_clone().unwrap();
            let mut reader = BufReader::new(stream);

            send(
                &mut writer,
                &ClientMessage::Exec {
                    argv: vec!["echo".into(), format!("conn-{i}")],
                    env: vec![],
                    cwd: None,
                },
            );

            let msgs = read_messages(&mut reader);
            let stdout = collect_stdout(&msgs);
            assert_eq!(stdout.trim(), format!("conn-{i}"));
            assert_eq!(find_exit_code(&msgs), Some(0));
        }));
    }

    for h in handles {
        h.join().unwrap();
    }
}

#[test]
fn large_output() {
    let (_dir, path) = start_server();
    let stream = UnixStream::connect(&path).unwrap();
    let mut writer = stream.try_clone().unwrap();
    let mut reader = BufReader::new(stream);

    // Generate 100KB of output.
    send(
        &mut writer,
        &ClientMessage::Exec {
            argv: vec![
                "sh".into(),
                "-c".into(),
                "dd if=/dev/zero bs=1024 count=100 2>/dev/null | base64".into(),
            ],
            env: vec![],
            cwd: None,
        },
    );

    let msgs = read_messages(&mut reader);
    let stdout = collect_stdout(&msgs);
    assert!(
        stdout.len() > 100_000,
        "expected at least 100KB of output, got {}",
        stdout.len()
    );
    assert_eq!(find_exit_code(&msgs), Some(0));
}

// ---------- End-to-end binary tests (serve process + exec process) ----------

#[test]
fn e2e_echo() {
    let (mut server, _dir, sock) = start_server_process();
    let (stdout, _, code) = run_exec(&sock, &["echo", "e2e works"], None);
    assert_eq!(code, 0);
    assert_eq!(stdout.trim(), "e2e works");
    server.kill().ok();
}

/// Wait (up to 5s) for a `serve` process to exit; kill it and fail otherwise.
fn wait_for_exit(server: &mut Child, after: &str) -> std::process::ExitStatus {
    let deadline = std::time::Instant::now() + Duration::from_secs(5);
    loop {
        match server.try_wait() {
            Ok(Some(status)) => return status,
            Ok(None) if std::time::Instant::now() < deadline => {
                thread::sleep(Duration::from_millis(50));
            }
            Ok(None) => {
                let _ = server.kill();
                let _ = server.wait();
                panic!("serve did not exit within 5s after {after}");
            }
            Err(e) => panic!("try_wait failed: {e}"),
        }
    }
}

#[test]
fn e2e_shutdown_exits_serve() {
    let (mut server, _dir, sock) = start_server_process();

    let status = Command::new(binary_path())
        .args(["shutdown", "--socket", &sock])
        .status()
        .expect("failed to run jumpstarter-exec shutdown");
    assert!(status.success(), "shutdown should exit 0");

    let wait = wait_for_exit(&mut server, "shutdown");
    assert!(
        wait.success(),
        "serve should exit 0 after shutdown, got {wait}"
    );
}

#[test]
fn e2e_sigterm_shuts_serve_down() {
    // kubelet stops the runtime container with SIGTERM, and it must end serve
    // the way a Shutdown request does. As a container's PID 1, serve has no
    // default action for SIGTERM, so an unhandled one is discarded until the
    // grace period's SIGKILL; here, outside a PID namespace, the default
    // action kills it instead. Either way the cleanup below is skipped.
    let (mut server, _dir, sock) = start_server_process();

    let status = Command::new("kill")
        .args(["-TERM", &server.id().to_string()])
        .status()
        .expect("failed to run kill");
    assert!(status.success(), "kill -TERM should succeed");

    let wait = wait_for_exit(&mut server, "SIGTERM");
    assert!(
        wait.success(),
        "serve should exit 0 after SIGTERM, got {wait}"
    );
    assert!(
        !std::path::Path::new(&sock).exists(),
        "serve should remove its socket on SIGTERM"
    );
}

#[test]
fn shutdown_sigterms_in_flight_exec() {
    // Ensure Shutdown marks the lifecycle closed under the same lock used
    // for child registration, then SIGTERMs tracked Exec children so they
    // do not outlive serve (important when we are PID 1 in a container).
    let (_dir, path) = start_server();
    let stream = UnixStream::connect(&path).unwrap();
    let mut writer = stream.try_clone().unwrap();
    let mut reader = BufReader::new(stream);

    send(
        &mut writer,
        &ClientMessage::Exec {
            argv: vec!["sleep".into(), "60".into()],
            env: vec![],
            cwd: None,
        },
    );

    let mut line = String::new();
    reader.read_line(&mut line).unwrap();
    let started: ServerMessage = serde_json::from_str(line.trim()).unwrap();
    let pid = match started {
        ServerMessage::Started { pid } => pid,
        other => panic!("expected Started, got {other:?}"),
    };
    assert!(
        unsafe { libc_kill(pid as i32, 0) } == 0,
        "sleep child {pid} should be alive before shutdown"
    );

    let shutdown = UnixStream::connect(&path).unwrap();
    let mut shutdown_writer = shutdown.try_clone().unwrap();
    let mut shutdown_reader = BufReader::new(shutdown);
    send(&mut shutdown_writer, &ClientMessage::Shutdown);
    let msgs = read_messages(&mut shutdown_reader);
    assert!(
        msgs.iter()
            .any(|m| matches!(m, ServerMessage::Exit { code: Some(0) })),
        "shutdown should ack with Exit 0, got {msgs:?}"
    );

    let deadline = std::time::Instant::now() + Duration::from_secs(5);
    while std::time::Instant::now() < deadline {
        if unsafe { libc_kill(pid as i32, 0) } != 0 {
            return;
        }
        thread::sleep(Duration::from_millis(50));
    }
    panic!("exec child pid {pid} still alive 5s after shutdown");
}

/// Signal 0 probe without taking a dependency on nix.
unsafe fn libc_kill(pid: i32, sig: i32) -> i32 {
    extern "C" {
        fn kill(pid: i32, sig: i32) -> i32;
    }
    kill(pid, sig)
}

#[test]
fn e2e_stderr() {
    let (mut server, _dir, sock) = start_server_process();
    let (_, stderr, code) = run_exec(&sock, &["sh", "-c", "echo oops >&2"], None);
    assert_eq!(code, 0);
    assert!(
        stderr.contains("oops"),
        "stderr should contain 'oops', got: {stderr}"
    );
    server.kill().ok();
}

#[test]
fn e2e_exit_code_propagation() {
    let (mut server, _dir, sock) = start_server_process();
    let (_, _, code) = run_exec(&sock, &["sh", "-c", "exit 7"], None);
    assert_eq!(code, 7);
    server.kill().ok();
}

#[test]
fn e2e_stdin_pipe() {
    let (mut server, _dir, sock) = start_server_process();
    let (stdout, _, code) = run_exec(&sock, &["cat"], Some(b"piped input\n"));
    assert_eq!(code, 0);
    assert_eq!(stdout.trim(), "piped input");
    server.kill().ok();
}

#[test]
fn e2e_large_output() {
    let (mut server, _dir, sock) = start_server_process();
    let (stdout, _, code) = run_exec(
        &sock,
        &[
            "sh",
            "-c",
            "dd if=/dev/zero bs=1024 count=100 2>/dev/null | base64",
        ],
        None,
    );
    assert_eq!(code, 0);
    assert!(
        stdout.len() > 100_000,
        "expected >100KB, got {} bytes",
        stdout.len()
    );
    server.kill().ok();
}

#[test]
fn e2e_concurrent_exec() {
    let (mut server, _dir, sock) = start_server_process();
    let mut handles = Vec::new();

    for i in 0..5 {
        let s = sock.clone();
        handles.push(thread::spawn(move || {
            let msg = format!("worker-{i}");
            let (stdout, _, code) = run_exec(&s, &["echo", &msg], None);
            assert_eq!(code, 0);
            assert_eq!(stdout.trim(), msg);
        }));
    }

    for h in handles {
        h.join().unwrap();
    }
    server.kill().ok();
}

/// Two `serve` processes racing to start on the same socket path: exactly
/// one must win and stay reachable, the other must fail cleanly with
/// "already listening" rather than silently displacing the winner.
#[test]
fn e2e_concurrent_start_loses_cleanly() {
    let dir = TempDir::new().unwrap();
    let sock = dir.path().join("race.sock");
    let path = sock.to_str().unwrap().to_string();

    let spawn = || {
        Command::new(binary_path())
            .args(["serve", "--socket", &path])
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::piped())
            .spawn()
            .expect("failed to spawn jumpstarter-exec serve")
    };
    let mut a = spawn();
    let mut b = spawn();

    // Whichever wins the publish race, the socket must appear promptly.
    wait_for_socket(&sock, &mut a);

    // Wait for the loser to exit.
    let deadline = std::time::Instant::now() + Duration::from_secs(5);
    let (status_a, status_b) = loop {
        let sa = a.try_wait().expect("poll a");
        let sb = b.try_wait().expect("poll b");
        if sa.is_some() || sb.is_some() {
            break (sa, sb);
        }
        assert!(
            std::time::Instant::now() < deadline,
            "neither process exited; concurrent-start race did not resolve"
        );
        thread::sleep(Duration::from_millis(20));
    };

    assert!(
        status_a.is_some() ^ status_b.is_some(),
        "expected exactly one process to exit as the loser, got a={status_a:?} b={status_b:?}"
    );
    let (loser, winner) = if status_a.is_some() {
        (&mut a, &mut b)
    } else {
        (&mut b, &mut a)
    };

    let mut stderr = String::new();
    if let Some(mut err) = loser.stderr.take() {
        use std::io::Read;
        err.read_to_string(&mut stderr).ok();
    }
    assert!(
        stderr.contains("another server is already listening"),
        "expected loser to report 'already listening', got: {stderr}"
    );

    // The winner's listener must still be reachable through socket_path.
    let (stdout, _, code) = run_exec(&path, &["echo", "still-alive"], None);
    assert_eq!(code, 0);
    assert_eq!(stdout.trim(), "still-alive");

    winner.kill().ok();
}

#[test]
fn e2e_nonexistent_command() {
    let (mut server, _dir, sock) = start_server_process();
    let (_, stderr, code) = run_exec(&sock, &["/no/such/binary"], None);
    assert_ne!(code, 0);
    assert!(
        stderr.contains("server error") || stderr.contains("spawn failed"),
        "stderr should mention error, got: {stderr}"
    );
    server.kill().ok();
}

#[test]
fn e2e_version_subcommand() {
    let output = Command::new(binary_path())
        .arg("version")
        .output()
        .expect("failed to run jumpstarter-exec version");
    assert!(output.status.success());
    let stdout = String::from_utf8_lossy(&output.stdout);
    assert!(
        stdout.starts_with("jumpstarter-exec "),
        "unexpected version output: {stdout}"
    );
}

#[test]
fn e2e_debug_json_logs_commands_and_io() {
    let dir = TempDir::new().unwrap();
    let sock = dir.path().join("debug.sock");
    let path = sock.to_str().unwrap().to_string();

    let mut server = Command::new(binary_path())
        .args([
            "serve",
            "--socket",
            &path,
            "--debug",
            "--log-format",
            "json",
        ])
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::piped())
        .spawn()
        .expect("failed to spawn jumpstarter-exec serve --debug");

    wait_for_socket(&sock, &mut server);

    let (stdout, _, code) = run_exec(&path, &["echo", "hello-debug"], None);
    assert_eq!(code, 0);
    assert_eq!(stdout.trim(), "hello-debug");

    server.kill().ok();
    let stderr = {
        let mut s = String::new();
        if let Some(mut err) = server.stderr.take() {
            use std::io::Read;
            err.read_to_string(&mut s).ok();
        }
        s
    };

    // Listening line is always emitted (info).
    assert!(
        stderr.lines().any(|l| {
            l.contains(r#""msg":"listening""#) && l.contains(r#""component":"jumpstarter-exec""#)
        }),
        "expected JSON listening log, got:\n{stderr}"
    );

    // Debug mode logs argv and I/O previews.
    assert!(
        stderr.lines().any(|l| {
            l.contains(r#""msg":"exec started""#) && l.contains("echo") && l.contains("hello-debug")
        }),
        "expected exec started with argv, got:\n{stderr}"
    );
    assert!(
        stderr
            .lines()
            .any(|l| l.contains(r#""msg":"stdout""#) && l.contains("hello-debug")),
        "expected stdout preview log, got:\n{stderr}"
    );
    assert!(
        stderr
            .lines()
            .any(|l| l.contains(r#""msg":"exec finished""#)),
        "expected exec finished log, got:\n{stderr}"
    );
}

#[test]
fn e2e_log_fields_appear_on_every_line() {
    let dir = TempDir::new().unwrap();
    let sock = dir.path().join("fields.sock");
    let path = sock.to_str().unwrap().to_string();

    let mut server = Command::new(binary_path())
        .args([
            "serve",
            "--socket",
            &path,
            "--log-field",
            "exporter=demo-abc",
            "--log-field",
            "namespace=jumpstarter-lab",
            "--log-field",
            "component=exporter",
        ])
        .env_remove("JUMPSTARTER_EXEC_LOG_FIELDS")
        .stdin(Stdio::null())
        .stdout(Stdio::null())
        .stderr(Stdio::piped())
        .spawn()
        .expect("failed to spawn serve with log fields");

    wait_for_socket(&sock, &mut server);

    let (_, _, code) = run_exec(&path, &["true"], None);
    assert_eq!(code, 0);

    server.kill().ok();
    let stderr = {
        let mut s = String::new();
        if let Some(mut err) = server.stderr.take() {
            use std::io::Read;
            err.read_to_string(&mut s).ok();
        }
        s
    };

    let json_lines: Vec<&str> = stderr.lines().filter(|l| l.starts_with('{')).collect();
    assert!(
        !json_lines.is_empty(),
        "expected JSON log lines, got:\n{stderr}"
    );
    for line in &json_lines {
        assert!(
            line.contains(r#""exporter":"demo-abc""#),
            "missing exporter field in: {line}"
        );
        assert!(
            line.contains(r#""namespace":"jumpstarter-lab""#),
            "missing namespace field in: {line}"
        );
        assert!(
            line.contains(r#""component":"exporter""#),
            "missing component=exporter in: {line}"
        );
    }
}

#[test]
fn serve_refuses_file_operations() {
    // File operations are a `connect` feature; `serve` must answer them with
    // `unsupported` and touch nothing.
    let (_dir, sock) = start_server();
    let target = _dir.path().join("written-by-serve");
    for msg in [
        ClientMessage::ReadFile {
            path: "/etc/hosts".into(),
        },
        ClientMessage::WriteFile {
            path: target.to_str().unwrap().into(),
            data: STANDARD.encode(b"x"),
            mode: None,
        },
        ClientMessage::RemoveAll {
            path: _dir.path().to_str().unwrap().into(),
        },
    ] {
        let mut stream = UnixStream::connect(&sock).unwrap();
        let mut reader = BufReader::new(stream.try_clone().unwrap());
        send(&mut stream, &msg);
        let msgs = read_messages(&mut reader);
        assert!(
            matches!(
                msgs.as_slice(),
                [ServerMessage::Error {
                    kind: Some(jumpstarter_exec::protocol::ErrorKind::Unsupported),
                    ..
                }]
            ),
            "{msgs:?}"
        );
    }
    assert!(!target.exists());
    assert!(_dir.path().exists());
}
