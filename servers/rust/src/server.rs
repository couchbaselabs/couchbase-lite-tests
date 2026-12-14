//! The HTTP server: request dispatch, the TDK's required headers, error responses, and the
//! session-level endpoints (`/`, `/newSession`, `/reset`, `/log`).

use crate::documents;
use crate::download::Downloader;
use crate::error::{as_object, Error, JsonObject, Result};
use crate::remote_log;
use crate::replication;
use crate::session::{lock, Session};
use culpa::{throw, throws};
use serde_json::{json, Map, Value};
use std::panic::{catch_unwind, AssertUnwindSafe};
use std::path::PathBuf;
use std::sync::{Arc, Mutex};
use tiny_http::{Header, Request, Response};
use tracing::{error, info, warn};


/// The version of the TDK API (`spec/api/api.yaml`) this server implements.
pub const ApiVersion: u32 = 2;

/// The `cbl` value reported by `GET /`. The TDK client only accepts names of known platforms, and
/// LiteCore's API is closest to Couchbase Lite C's, so for now we claim to be that.
pub const CBLPlatformName: &str = "couchbase-lite-c";

const NumThreads: usize = 8;


/// A handler's successful response body: a JSON value, or nothing.
pub type Body = Option<Value>;

type Handler = fn(&Context, &Map<String, Value>) -> Result<Body>;

/// The state passed to a handler.
pub struct Context<'a> {
    pub server:  &'a Server,
    session:     Option<Arc<Session>>,
}

impl Context<'_> {
    /// The session named by the request's `CBLTest-Client-ID` header.
    pub fn session(&self) -> Result<&Arc<Session>> {
        return self.session.as_ref().ok_or_else(|| Error::Request("No session".into()))
    }
}


pub struct Server {
    pub uuid:       String,
    pub files_dir:  PathBuf,
    downloader:     Arc<Downloader>,
    /// The current session. Like the other platforms' servers, there's only one at a time.
    session:        Mutex<Option<Arc<Session>>>,
}

impl Server {
    #[throws]
    pub fn new(files_dir: PathBuf) -> Server {
        // Start fresh: delete any sessions left from a previous run.
        let sessions_dir = files_dir.join("sessions");
        if sessions_dir.exists() {
            std::fs::remove_dir_all(&sessions_dir)?;
        }
        std::fs::create_dir_all(&sessions_dir)?;
        return Server {
            uuid: uuid::Uuid::new_v4().to_string(),
            downloader: Arc::new(Downloader::new(files_dir.join("downloads"))),
            files_dir,
            session: Mutex::new(None),
        }
    }

    /// Listens on the port, handling requests until the process exits.
    pub fn run(self: Arc<Self>, port: u16) -> std::result::Result<(), Box<dyn std::error::Error + Send + Sync>> {
        let http = Arc::new(tiny_http::Server::http(("0.0.0.0", port))?);
        let threads: Vec<_> = (0..NumThreads).map(|_| {
            let (server, http) = (self.clone(), http.clone());
            std::thread::spawn(move || {
                for request in http.incoming_requests() {
                    server.handle(request);
                }
            })
        }).collect();
        for thread in threads {
            _ = thread.join();
        }
        return Ok(())
    }

    fn handle(&self, mut request: Request) {
        let path = request.url().split('?').next().unwrap_or_default().to_string();
        let name = format!("{} {path}", request.method());
        info!("Request {name}");
        let (status, body) = match catch_unwind(AssertUnwindSafe(|| self.dispatch(&mut request, &path))) {
            Ok(Ok(body)) => (200, body),
            Ok(Err(err)) => {
                warn!("Response {name}: {err}");
                (err.status(), Some(err.to_json()))
            }
            Err(panic) => {
                // A `todo!()` (an unimplemented LiteCore feature) or a bug: report, don't crash.
                let message = panic.downcast_ref::<String>().cloned()
                    .or_else(|| panic.downcast_ref::<&str>().map(|s| s.to_string()))
                    .unwrap_or_else(|| "panic".into());
                error!("Response {name}: PANIC: {message}");
                let status = if message.starts_with("not yet implemented") { 501 } else { 500 };
                (status, Some(json!({"domain": "TESTSERVER", "code": status, "message": message})))
            }
        };

        let mut response = Response::from_data(body.map(|b| b.to_string()).unwrap_or_default())
            .with_status_code(status);
        for (name, value) in [
            ("CBLTest-API-Version", ApiVersion.to_string().as_str()),
            ("CBLTest-Server-ID", &self.uuid),
            ("Content-Type", "application/json"),
            ("Cache-Control", "no-cache, no-store, must-revalidate, private, max-age=0"),
        ] {
            response.add_header(Header::from_bytes(name, value).unwrap());
        }
        if let Err(e) = request.respond(response) {
            warn!("Couldn't send response to {name}: {e}");
        }
    }

    #[throws]
    fn dispatch(&self, request: &mut Request, path: &str) -> Body {
        let header = |name: &str| request.headers().iter()
            .find(|h| h.field.as_str().as_str().eq_ignore_ascii_case(name))
            .map(|h| h.value.as_str().to_string());
        let method = request.method().as_str().to_ascii_uppercase();

        if (method.as_str(), path) == ("GET", "/") {
            return Some(self.server_info())
        }
        if method != "POST" {
            throw!(Error::Request(format!("Unsupported method {method}")));
        }
        if header("CBLTest-API-Version").and_then(|v| v.parse().ok()) != Some(ApiVersion) {
            throw!(Error::Request(format!("API version mismatched or missing; this server implements version {ApiVersion}")));
        }
        let handler: Handler = match path {
            "/newSession"                   => Self::new_session,
            "/reset"                        => Self::reset,
            "/log"                          => Self::log,
            "/getAllDocuments"              => documents::get_all_documents,
            "/getDocument"                  => documents::get_document,
            "/updateDatabase"               => documents::update_database,
            "/snapshotDocuments"            => documents::snapshot_documents,
            "/verifyDocuments"              => documents::verify_documents,
            "/runQuery"                     => documents::query,
            "/performMaintenance"           => documents::perform_maintenance,
            "/startReplicator"              => replication::start_replicator,
            "/stopReplicator"               => replication::stop_replicator,
            "/getReplicatorStatus"          => replication::replicator_status,
            "/startListener"                => replication::start_listener,
            "/stopListener"                 => replication::stop_listener,
            "/startMultipeerReplicator"     => replication::start_multipeer_replicator,
            "/stopMultipeerReplicator"      => replication::stop_multipeer_replicator,
            "/getMultipeerReplicatorStatus" => replication::multipeer_replicator_status,
            _ => throw!(Error::NotFound(format!("No such endpoint {path}"))),
        };

        let session = if path == "/newSession" {
            None
        } else {
            let Some(client_id) = header("CBLTest-Client-ID") else {
                throw!(Error::Request("Missing CBLTest-Client-ID header".into()))
            };
            match lock(&self.session).clone() {
                Some(session) if session.id == client_id => Some(session),
                _ => throw!(Error::Request(format!("Session '{client_id}' not found"))),
            }
        };

        let mut text = String::new();
        request.as_reader().read_to_string(&mut text)?;
        let body = if text.trim().is_empty() { Value::Object(Map::new()) } else { serde_json::from_str(&text)? };
        return handler(&Context { server: self, session }, as_object(&body)?)?
    }

    /// `GET /`
    fn server_info(&self) -> Value {
        let mut device = json!({
            "systemName": std::env::consts::OS,
            "systemVersion": os_version(),
            "model": std::env::consts::ARCH,
        });
        if device["systemVersion"].as_str() == Some("") {
            device["systemVersion"] = json!("unknown");
        }
        let version = litecore_ffi::c5_litecore_version();
        return json!({
            "version": version.split(' ').next().unwrap_or_default(),
            "apiVersion": ApiVersion,
            "cbl": CBLPlatformName,
            "device": device,
            "additionalInfo": format!("Rust LiteCore (litecore-ffi) {version}"),
        })
    }

    /// `POST /newSession`
    #[throws]
    fn new_session(ctx: &Context, body: &Map<String, Value>) -> Body {
        let server = ctx.server;
        let id = body.str("id")?;
        let mut current = lock(&server.session);
        if current.as_ref().is_some_and(|s| s.id == id) {
            throw!(Error::Request(format!("Session '{id}' already exists")));
        }
        *current = None;    // Dropping the old session resets it (deleting its databases).

        match body.opt_object("logging")? {
            Some(logging) => remote_log::connect(logging.str("url")?, id, logging.str("tag")?),
            None          => remote_log::disconnect(),
        }
        info!("Starting new session '{id}'");
        let sessions_dir = server.files_dir.join("sessions");
        *current = Some(Arc::new(Session::new(id, &sessions_dir, server.downloader.clone())?));
        return Some(json!({}))
    }

    /// `POST /reset`
    #[throws]
    fn reset(ctx: &Context, body: &Map<String, Value>) -> Body {
        let session = ctx.session()?;
        session.reset()?;
        if let Some(test) = body.opt_str("test")? {
            info!(">>>>>>>>>> {test} <<<<<<<<<<");
        }
        for (name, spec) in body.opt_object("databases")?.into_iter().flatten() {
            let spec = match spec {
                Value::Null      => &Map::new(),
                Value::Object(o) => o,
                _ => throw!(Error::Request(format!("Spec of database '{name}' must be an object"))),
            };
            match (spec.opt_strings("collections")?, spec.opt_str("dataset")?) {
                (Some(_), Some(_)) =>
                    throw!(Error::Request(format!("Database '{name}' cannot have both collections and dataset"))),
                (Some(collections), None) => {
                    if collections.is_empty() {
                        throw!(Error::Request(format!("Collections of database '{name}' cannot be empty")));
                    }
                    session.create_database(name, &collections)?
                }
                (None, Some(url)) => session.create_database_from_dataset(name, url)?,
                (None, None)      => session.create_database(name, &[])?,
            }
        }
        return None
    }

    /// `POST /log`
    #[throws]
    fn log(_ctx: &Context, body: &Map<String, Value>) -> Body {
        info!(target: "TestServer", "{}", body.str("message")?);
        return None
    }
}

/// The OS version, best-effort.
fn os_version() -> String {
    let command = if cfg!(target_os = "macos") { ("sw_vers", "-productVersion") } else { ("uname", "-r") };
    return std::process::Command::new(command.0).arg(command.1).output()
        .map(|out| String::from_utf8_lossy(&out.stdout).trim().to_string())
        .unwrap_or_default()
}
