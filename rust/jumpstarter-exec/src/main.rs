use std::collections::BTreeMap;
use std::env;
use std::process;

use jumpstarter_exec::log::{parse_log_fields, LogFormat};
use jumpstarter_exec::server::{self, ServeOptions};

const DEFAULT_SOCKET: &str = "/shared/launcher.sock";

/// Git-derived version, embedded at compile time by `build.rs`.
const VERSION: &str = env!("GIT_VERSION");

fn main() {
    let args: Vec<String> = env::args().collect();

    if args.len() < 2 {
        usage();
        process::exit(1);
    }

    match args[1].as_str() {
        "version" => {
            println!("jumpstarter-exec {VERSION}");
        }
        "serve" => {
            let rest = &args[2..];
            let socket =
                parse_option(rest, "--socket").unwrap_or_else(|| DEFAULT_SOCKET.to_string());
            let debug = flag_present(rest, "--debug") || env_truthy("JUMPSTARTER_EXEC_DEBUG");
            let log_format = parse_option(rest, "--log-format")
                .and_then(|s| LogFormat::parse(&s))
                .unwrap_or(LogFormat::Json);

            let log_fields = match collect_log_fields(rest) {
                Ok(f) => f,
                Err(e) => {
                    eprintln!("jumpstarter-exec serve: {e}");
                    process::exit(1);
                }
            };

            let opts = ServeOptions {
                debug,
                log_format,
                log_fields,
            };
            server::handle_sigterm();
            if let Err(e) = server::serve_with(&socket, opts) {
                eprintln!("jumpstarter-exec serve: {e}");
                process::exit(1);
            }
        }
        "exec" => {
            let separator = args.iter().position(|a| a == "--").unwrap_or_else(|| {
                eprintln!("Usage: jumpstarter-exec exec [--socket <path>] -- <command> [args...]");
                process::exit(1);
            });

            let opts_only = &args[2..separator];
            let socket =
                parse_option(opts_only, "--socket").unwrap_or_else(|| DEFAULT_SOCKET.to_string());

            let argv: Vec<String> = args[separator + 1..].to_vec();
            if argv.is_empty() {
                eprintln!("jumpstarter-exec exec: no command specified after '--'");
                process::exit(1);
            }

            match jumpstarter_exec::client::exec(&socket, argv) {
                Ok(code) => process::exit(code),
                Err(e) => {
                    eprintln!("jumpstarter-exec exec: {e}");
                    process::exit(1);
                }
            }
        }
        "shutdown" => {
            let rest = &args[2..];
            let socket =
                parse_option(rest, "--socket").unwrap_or_else(|| DEFAULT_SOCKET.to_string());
            match jumpstarter_exec::client::shutdown(&socket) {
                Ok(code) => process::exit(code),
                Err(e) => {
                    eprintln!("jumpstarter-exec shutdown: {e}");
                    process::exit(1);
                }
            }
        }
        "connect" => connect(&args[2..]),
        other => {
            eprintln!("jumpstarter-exec: unknown subcommand '{other}'");
            usage();
            process::exit(1);
        }
    }
}

#[cfg(feature = "connect")]
fn connect(rest: &[String]) {
    use jumpstarter_exec::connect::{self, ConnectOptions};
    use jumpstarter_exec::policy::Policy;
    use std::path::PathBuf;
    use std::time::Duration;

    let fail = |msg: String| -> ! {
        eprintln!("jumpstarter-exec connect: {msg}");
        process::exit(1);
    };
    let required = |flag: &str| {
        parse_option(rest, flag).unwrap_or_else(|| fail(format!("{flag} is required")))
    };

    let endpoint = required("--endpoint");
    let namespace = required("--namespace");
    let name = required("--name");
    let token_file = PathBuf::from(required("--token-file"));
    let base_dir = PathBuf::from(required("--base-dir"));
    let ca_file = parse_option(rest, "--ca-file").map(PathBuf::from);
    let allowed = parse_all_options(rest, "--allow");
    let allowed = (!allowed.is_empty()).then_some(allowed);
    let status_interval = match parse_option(rest, "--status-interval") {
        None => Duration::from_secs(30),
        Some(s) => match s.parse::<u64>() {
            Ok(n) if n > 0 => Duration::from_secs(n),
            _ => fail(format!(
                "--status-interval must be a positive number of seconds: {s}"
            )),
        },
    };
    let policy = Policy::new(&base_dir, allowed).unwrap_or_else(|e| fail(e.to_string()));
    let log_fields = collect_log_fields(rest).unwrap_or_else(|e| fail(e));

    let opts = ConnectOptions {
        endpoint,
        namespace,
        name,
        token_file,
        ca_file,
        policy,
        status_interval,
        agent_version: VERSION.to_string(),
        debug: flag_present(rest, "--debug") || env_truthy("JUMPSTARTER_EXEC_DEBUG"),
        log_format: parse_option(rest, "--log-format")
            .and_then(|s| LogFormat::parse(&s))
            .unwrap_or(LogFormat::Json),
        log_fields,
    };
    if let Err(e) = connect::run(opts) {
        fail(e.to_string());
    }
}

#[cfg(not(feature = "connect"))]
fn connect(_rest: &[String]) {
    eprintln!(
        "jumpstarter-exec connect: this build does not include the host agent; \
         build with `--features connect`"
    );
    process::exit(1);
}

fn usage() {
    eprintln!("Usage: jumpstarter-exec <serve|exec|shutdown|connect|version> [options]");
    eprintln!();
    eprintln!("Subcommands:");
    eprintln!("  serve   [--socket <path>] [--debug] [--log-format json|text]");
    eprintln!("          [--log-field key=value]...");
    eprintln!("          Listen for exec requests (JSON logs by default)");
    eprintln!("  exec    [--socket <path>] -- <cmd> [...]");
    eprintln!("          Execute a command remotely");
    eprintln!("  shutdown [--socket <path>]");
    eprintln!("          Ask serve to exit (ExitAndReplace / exitOnLeaseEnd)");
    eprintln!("  connect --endpoint <host:port> --namespace <ns> --name <host-agent>");
    eprintln!("          --token-file <path> --base-dir <dir> [--ca-file <pem>]");
    eprintln!("          [--allow <absolute-path>]... [--status-interval <secs>]");
    eprintln!("          Dial out to the controller as a host agent (JEP-0021);");
    eprintln!("          needs a build with `--features connect`");
    eprintln!("  version  Print version and exit");
    eprintln!();
    eprintln!("Log context (JEP-0013 persistent fields on every line):");
    eprintln!("  --log-field key=value   (repeatable), e.g. --log-field exporter=demo-abc");
    eprintln!("  JUMPSTARTER_EXEC_LOG_FIELDS=key=value,key=value");
    eprintln!("  Common keys: component, exporter, namespace");
    eprintln!();
    eprintln!("Debug: --debug or JUMPSTARTER_EXEC_DEBUG=1 logs argv and I/O previews");
}

/// Merge log fields from env and repeatable `--log-field` flags.
/// CLI flags override env on key collision.
fn collect_log_fields(args: &[String]) -> Result<BTreeMap<String, String>, String> {
    let mut fields = BTreeMap::new();
    if let Ok(raw) = env::var("JUMPSTARTER_EXEC_LOG_FIELDS") {
        fields.extend(parse_log_fields(&raw)?);
    }
    for pair in parse_all_options(args, "--log-field") {
        let parsed = parse_log_fields(&pair)?;
        fields.extend(parsed);
    }
    Ok(fields)
}

/// Parse a `--flag value` pair from a slice of arguments.
fn parse_option(args: &[String], flag: &str) -> Option<String> {
    args.windows(2).find(|w| w[0] == flag).map(|w| w[1].clone())
}

/// Collect every `--flag value` occurrence.
fn parse_all_options(args: &[String], flag: &str) -> Vec<String> {
    args.windows(2)
        .filter(|w| w[0] == flag)
        .map(|w| w[1].clone())
        .collect()
}

fn flag_present(args: &[String], flag: &str) -> bool {
    args.iter().any(|a| a == flag)
}

fn env_truthy(name: &str) -> bool {
    match env::var(name) {
        Ok(v) => matches!(v.as_str(), "1" | "true" | "TRUE" | "yes" | "YES"),
        Err(_) => false,
    }
}
