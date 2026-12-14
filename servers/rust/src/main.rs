//! TDK test server for the Rust implementation of LiteCore.
//!
//! Implements the REST API in `spec/api/api.yaml` (version 2) on top of `litecore-ffi`.
//! Features LiteCore doesn't have yet are `todo!()`s, which respond with HTTP 501.

#![allow(non_upper_case_globals)]
#![allow(clippy::needless_return)]

mod documents;
mod download;
mod error;
mod keypath;
mod remote_log;
mod replication;
mod server;
mod session;

use server::Server;
use std::path::PathBuf;
use std::process::ExitCode;
use std::sync::Arc;
use tracing_subscriber::layer::SubscriberExt;
use tracing_subscriber::util::SubscriberInitExt;
use tracing_subscriber::EnvFilter;

const DefaultPort: u16 = 8080;
const DefaultFilesSubdir: &str = "CBL-Rust-TestServer";

struct Options {
    port:       u16,
    files_dir:  PathBuf,
}

fn usage() -> String {
    return "Usage: testserver [--port <port>] [--files-dir <dir>]".to_string()
}

fn parse_args() -> Result<Options, String> {
    let mut options = Options {
        port: DefaultPort,
        files_dir: std::env::temp_dir().join(DefaultFilesSubdir),
    };
    let mut args = std::env::args().skip(1);
    while let Some(arg) = args.next() {
        let mut value = || args.next().ok_or_else(|| format!("Missing value for {arg}"));
        match arg.as_str() {
            "--port" => {
                let v = value()?;
                options.port = v.parse().ok().filter(|&p| p > 0)
                    .ok_or_else(|| format!("Invalid --port value \"{v}\" (expected an integer in 1..65535)"))?;
            }
            "--files-dir" => {
                let v = value()?;
                if v.is_empty() {
                    return Err("Invalid --files-dir value: the directory cannot be empty".into())
                }
                options.files_dir = PathBuf::from(v);
            }
            "--help" | "-h" => return Err(usage()),
            _ => return Err(format!("Unknown argument: {arg}")),
        }
    }
    return Ok(options)
}

fn main() -> ExitCode {
    let options = match parse_args() {
        Ok(options) => options,
        Err(message) => {
            eprintln!("Error: {message}\n{}", usage());
            return ExitCode::FAILURE
        }
    };

    // Log to the console (filtered by $RUST_LOG, default "info") and to LogSlurp when connected.
    let filter = EnvFilter::try_from_default_env().unwrap_or_else(|_| EnvFilter::new("info"));
    tracing_subscriber::registry()
        .with(filter)
        .with(tracing_subscriber::fmt::layer())
        .with(tracing_subscriber::fmt::layer().with_ansi(false).without_time()
            .with_writer(remote_log::RemoteWriter))
        .init();

    let server = match Server::new(options.files_dir.clone()) {
        Ok(server) => Arc::new(server),
        Err(e) => {
            eprintln!("Error: couldn't set up files directory {}: {e}", options.files_dir.display());
            return ExitCode::FAILURE
        }
    };
    println!("Using Rust LiteCore {}", litecore_ffi::c5_litecore_version());
    println!("Using files directory {}", options.files_dir.display());
    println!("Listening on port {}...", options.port);
    if let Err(e) = server.run(options.port) {
        eprintln!("Error: {e}");
        return ExitCode::FAILURE
    }
    return ExitCode::SUCCESS
}
