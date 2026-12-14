//! Handlers for replicator, P2P listener and multipeer endpoints.

use crate::bad_request;
use crate::error::{Error, JsonObject, Result};
use crate::server::{Body, Context};
use crate::session::{collection_full_name, lock, parse_collection};
use culpa::throws;
use litecore::db::CollectionID;
use litecore::document::DocID;
use litecore::replicator::blip::websocket::{Authenticator, WebSocketConfig};
use litecore::replicator::config::{CollectionConfig, Mode, ReplicatorConfig};
use litecore::replicator::replicator::ReplicatedDocumentFlags;
use litecore::replicator::types::ReplicatorEvent;
use litecore_ffi::api::replicator::{C5ReplicatedDocuments, C5Replicator, C5ReplicatorDelegate};
use serde_json::{json, Map, Value};
use std::collections::HashMap;
use std::sync::{Arc, Mutex, MutexGuard};
use tracing::info;


/// A replicator started by `/startReplicator`, and the status its delegate has collected.
pub struct ReplicatorEntry {
    replicator: Arc<C5Replicator>,
    status:     Arc<Mutex<Status>>,
}

impl ReplicatorEntry {
    pub fn stop(&self) {
        // LiteCore's `Replicator::stop()` panics if the replicator has already stopped.
        if self.current_status().activity != "STOPPED" {
            self.replicator.clone().stop();
        }
    }

    /// The status, brought up to date with the replicator's latest event. (The delegate can miss
    /// events: litecore-ffi stops forwarding them if a burst of Progress events overflows its
    /// broadcast channel.)
    fn current_status(&self) -> MutexGuard<'_, Status> {
        let mut status = lock(&self.status);
        if let Some(event) = self.replicator.current_event() {
            status.update(event);
        }
        return status
    }
}

#[derive(Default)]
struct Status {
    activity:        &'static str,
    error:           Option<Value>,
    /// Document events not yet returned by `/getReplicatorStatus`.
    documents:       Vec<Value>,
}

impl Status {
    fn update(&mut self, event: ReplicatorEvent) {
        if self.activity == "STOPPED" {
            return  // Stopped is final. (LiteCore can post a stray Busy event after Stopped.)
        }
        self.activity = match event {
            ReplicatorEvent::Connecting       => "CONNECTING",
            ReplicatorEvent::Connected{..}    => "BUSY",
            ReplicatorEvent::Busy             => "BUSY",
            ReplicatorEvent::Idle             => "IDLE",
            ReplicatorEvent::Progress(_)      => return,
            ReplicatorEvent::Stopped(error, message) => {
                self.error = error.map(|code| json!({"domain": "CBL", "code": code as i32, "message": message}));
                "STOPPED"
            }
        };
    }
}

/// Receives the replicator's events and records them in a `Status`.
struct Delegate(Arc<Mutex<Status>>);

impl C5ReplicatorDelegate for Delegate {
    fn replicator_event(&self, event: ReplicatorEvent) {
        lock(&self.0).update(event);
    }

    fn replicator_docs(&self, docs: C5ReplicatedDocuments) {
        let collection = collection_full_name(&docs.collection);
        let mut status = lock(&self.0);
        for doc in docs.documents {
            let mut flags = Vec::new();
            if doc.flags.contains(ReplicatedDocumentFlags::Deleted) {
                flags.push("DELETED");
            }
            if doc.flags.intersects(ReplicatedDocumentFlags::Revoked | ReplicatedDocumentFlags::Removed) {
                flags.push("ACCESSREMOVED");
            }
            let mut entry = json!({
                "collection": collection,
                "documentID": doc.id.to_string(),
                "isPush": docs.pushed,
                "flags": flags,
            });
            if let Some(error) = doc.error {
                entry["error"] = json!({"domain": "CBL", "code": error.code as i32, "message": error.message});
            }
            status.documents.push(entry);
        }
    }
}


/// `POST /startReplicator`
#[throws]
pub fn start_replicator(ctx: &Context, body: &Map<String, Value>) -> Body {
    let session = ctx.session()?;
    let config = body.object("config")?;
    let reset = body.bool_or("reset", false)?;
    let db = session.database(config.str("database")?)?;
    let url = config.str("endpoint")?;

    let continuous = config.bool_or("continuous", false)?;
    let mode = if continuous { Mode::Continuous } else { Mode::Once };
    let (push, pull) = match config.opt_str("replicatorType")?.unwrap_or("pushAndPull").to_ascii_lowercase().as_str() {
        "pushandpull" => (mode, mode),
        "push"        => (mode, Mode::None),
        "pull"        => (Mode::None, mode),
        other         => bad_request!("Invalid replicatorType '{other}'"),
    };

    let mut collections: HashMap<CollectionID, CollectionConfig> = HashMap::new();
    for entry in config.opt_array("collections")?.map(Vec::as_slice).unwrap_or_default() {
        let Some(entry) = entry.as_object() else { bad_request!("Items of 'collections' must be objects") };
        let names = entry.strings("names")?;
        if names.is_empty() {
            bad_request!("No collections specified");
        }
        for key in ["pushFilter", "pullFilter"] {
            if let Some(filter) = entry.opt_object(key)? {
                // See spec/api/replication-filters.md
                match filter.str("name")? {
                    "documentIDs" | "deletedDocumentsOnly" => todo!("replication filters"),
                    other => bad_request!("Unknown {key} '{other}'"),
                }
            }
        }
        if let Some(resolver) = entry.opt_object("conflictResolver")? {
            // See spec/api/conflict-resolvers.md
            match resolver.str("name")? {
                "local-wins" | "remote-wins" | "delete" | "merge" | "merge-dict" => todo!("custom conflict resolvers"),
                other => bad_request!("Unknown conflict resolver '{other}'"),
            }
        }
        let doc_ids = entry.opt_strings("documentIDs")?
            .map(|ids| ids.iter().map(|id| DocID::new(id)
                .map_err(|_| Error::Request(format!("Invalid document ID '{id}'"))))
                .collect::<Result<Vec<_>>>())
            .transpose()?;
        let coll_config = CollectionConfig {
            push, pull,
            channels: entry.opt_strings("channels")?,
            doc_ids,
            reset_checkpoint: reset,
        };
        for name in names {
            let id = parse_collection(&name)?;
            if !db.collection_exists(&id)? {
                bad_request!("Collection '{name}' not found");
            }
            collections.insert(id, coll_config.clone());
        }
    }
    if collections.is_empty() {
        // For tests that don't specify collections, replicate the default collection:
        collections.insert(parse_collection("_default._default")?,
                           CollectionConfig { push, pull, reset_checkpoint: reset, ..Default::default() });
    }

    let authenticator = match config.opt_object("authenticator")? {
        None => Authenticator::None,
        Some(auth) => match auth.str("type")?.to_ascii_uppercase().as_str() {
            "BASIC"   => Authenticator::Basic {
                username: auth.str("username")?.to_string(),
                password: auth.str("password")?.to_string(),
            },
            "SESSION" => Authenticator::Session {
                id: auth.str("sessionID")?.to_string(),
                cookie_name: auth.opt_str("cookieName")?.map(str::to_string),
            },
            "BEARER"  => todo!("bearer-token authentication"),
            other     => bad_request!("Unsupported authenticator type '{other}'"),
        }
    };
    let headers = config.opt_object("headers")?
        .map(|h| h.iter()
            .map(|(k, v)| v.as_str().map(|v| (k.clone(), v.to_string()))
                .ok_or_else(|| Error::Request("Header values must be strings".into())))
            .collect::<Result<HashMap<_, _>>>())
        .transpose()?;
    if config.get_opt("pinnedServerCert").is_some() && url.starts_with("wss://") {
        todo!("pinned server certificates");
    }
    if !config.bool_or("enableAutoPurge", true)? {
        todo!("disabling auto-purge");
    }
    let enable_doc_listener = config.bool_or("enableDocumentListener", false)?;

    let repl_config = ReplicatorConfig {
        url: url.to_string(),
        websocket_config: WebSocketConfig { authenticator, headers, ..Default::default() },
        collections,
        ..Default::default()
    };
    let replicator = db.create_replicator(repl_config)?;
    let status = Arc::new(Mutex::new(Status { activity: "CONNECTING", ..Default::default() }));
    replicator.clone().start(Arc::new(Delegate(status.clone())), enable_doc_listener);

    let id = uuid::Uuid::new_v4().to_string();
    info!("Started replicator {id} to {url}");
    lock(&session.replicators).insert(id.clone(), Arc::new(ReplicatorEntry { replicator, status }));
    return Some(json!({"id": id}))
}

#[throws]
fn replicator(ctx: &Context, body: &Map<String, Value>) -> Arc<ReplicatorEntry> {
    let id = body.str("id")?;
    let Some(repl) = lock(&ctx.session()?.replicators).get(id).cloned() else {
        bad_request!("Replicator '{id}' not found")
    };
    return repl
}

/// `POST /stopReplicator`
#[throws]
pub fn stop_replicator(ctx: &Context, body: &Map<String, Value>) -> Body {
    replicator(ctx, body)?.stop();
    return None
}

/// `POST /getReplicatorStatus`
#[throws]
pub fn replicator_status(ctx: &Context, body: &Map<String, Value>) -> Body {
    let repl = replicator(ctx, body)?;
    let mut status = repl.current_status();
    let completed = matches!(status.activity, "IDLE" | "STOPPED");
    let mut result = json!({
        "activity": status.activity,
        "progress": {"completed": completed},
    });
    if let Some(error) = &status.error {
        result["error"] = error.clone();
    }
    if !status.documents.is_empty() {
        result["documents"] = Value::Array(std::mem::take(&mut status.documents));
    }
    return Some(result)
}


//-------- Not implemented in LiteCore yet:

/// `POST /startListener`
pub fn start_listener(_ctx: &Context, _body: &Map<String, Value>) -> Result<Body> {
    todo!("P2P listener")
}

/// `POST /stopListener`
pub fn stop_listener(_ctx: &Context, _body: &Map<String, Value>) -> Result<Body> {
    todo!("P2P listener")
}

/// `POST /startMultipeerReplicator`
pub fn start_multipeer_replicator(_ctx: &Context, _body: &Map<String, Value>) -> Result<Body> {
    todo!("multipeer replicator")
}

/// `POST /stopMultipeerReplicator`
pub fn stop_multipeer_replicator(_ctx: &Context, _body: &Map<String, Value>) -> Result<Body> {
    todo!("multipeer replicator")
}

/// `POST /getMultipeerReplicatorStatus`
pub fn multipeer_replicator_status(_ctx: &Context, _body: &Map<String, Value>) -> Result<Body> {
    todo!("multipeer replicator")
}
