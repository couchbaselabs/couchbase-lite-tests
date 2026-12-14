//! Handlers for document and query endpoints.

use crate::bad_request;
use crate::error::{Error, JsonObject, Result};
use crate::keypath::{apply_delta, compare};
use crate::server::{Body, Context};
use crate::session::{lock, parse_collection, Session, Snapshot};
use culpa::{throw, throws};
use litecore::db::{BlobDigest, CollectionID, MaintenanceType};
use litecore::document::{DocID, DocumentFlags};
use litecore::fleece::{Container, SharedKeys, Trust};
use litecore_ffi::api::connection::C5Connection;
use litecore_ffi::api::database::C5Database;
use litecore_ffi::api::document::{c5_json_to_fleece, c5_new_document, C5Document};
use litecore_ffi::api::query::{C5RowReceiver, C5RowValue};
use serde_json::{json, Map, Value};
use std::collections::HashSet;
use std::sync::{Arc, Mutex};


//-------- Document helpers:

/// Decodes Fleece data (a document body or query result) to JSON.
#[throws]
fn fleece_to_json(data: &[u8], shared_keys: Option<Vec<String>>) -> Value {
    if data.is_empty() {
        return Value::Object(Map::new())
    }
    let shared_keys = shared_keys.map(SharedKeys::with_keys).transpose()?.map(Arc::new);
    let container = Container::new(data, shared_keys, Trust::Untrusted)?;
    return serde_json::from_str(&container.root().to_json())
        .map_err(|e| Error::Server(format!("Couldn't parse JSON of Fleece: {e}")))?
}

/// The properties of a document, as JSON. (Its body is encoded with the database's shared keys.)
#[throws]
fn document_properties(conn: &C5Connection, doc: &C5Document) -> Value {
    return fleece_to_json(&doc.body(), Some(conn.shared_keys(0)))?
}

#[throws]
fn doc_id(id: &str) -> DocID {
    return DocID::new(id).map_err(|_| Error::Request(format!("Invalid document ID '{id}'")))?
}

#[throws]
fn existing_collection(conn: &C5Connection, name: &str) -> CollectionID {
    let id = parse_collection(name)?;
    if !conn.collection_exists(id.clone()) {
        bad_request!("Collection '{name}' not found");
    }
    return id
}

/// Reads the properties of a live (not deleted) document, or None if there isn't one.
#[throws]
fn read_document(conn: &C5Connection, collection: &str, id: &str) -> Option<Value> {
    let coll = existing_collection(conn, collection)?;
    return match conn.get_document(&coll, &doc_id(id)?, false, false)? {
        Some(doc) => Some(document_properties(conn, &doc)?),
        None      => None,
    }
}

/// The JSON metadata dict of a blob.
fn blob_dict(digest: BlobDigest, length: usize, content_type: &str) -> Value {
    return json!({
        "@type": "blob",
        "content_type": content_type,
        "digest": digest.to_string(),
        "length": length,
    })
}

fn update_type(item: &Map<String, Value>) -> Result<UpdateType> {
    return match item.str("type")?.to_ascii_uppercase().as_str() {
        "UPDATE" => Ok(UpdateType::Update),
        "DELETE" => Ok(UpdateType::Delete),
        "PURGE"  => Ok(UpdateType::Purge),
        other    => Err(Error::Request(format!("Invalid update type '{other}'"))),
    }
}

#[derive(PartialEq)]
enum UpdateType { Update, Delete, Purge }

fn objects<'v>(items: &'v [Value], key: &str) -> Result<Vec<&'v Map<String, Value>>> {
    return items.iter()
        .map(|v| v.as_object().ok_or_else(|| Error::Request(format!("Items of '{key}' must be objects"))))
        .collect()
}


//-------- Handlers:

/// `POST /getAllDocuments`
#[throws]
pub fn get_all_documents(ctx: &Context, body: &Map<String, Value>) -> Body {
    let db = ctx.session()?.database(body.str("database")?)?;
    let conn = db.read()?;
    let mut result = Map::new();
    for name in body.strings("collections")? {
        if !conn.collection_exists(parse_collection(&name)?) {
            continue;
        }
        let rows = run_query(&db, &format!("SELECT meta().id, meta().revisionID FROM {name}"))?;
        let docs: Vec<Value> = rows.into_iter()
            .map(|row| {
                // LiteCore's revisionID is the entire version vector; CBL's is the current version.
                let rev = row.get("revisionID").and_then(Value::as_str).unwrap_or_default();
                json!({"id": row.get("id"), "rev": rev.split([',', ';']).next()})
            })
            .collect();
        result.insert(name, Value::Array(docs));
    }
    return Some(Value::Object(result))
}

/// `POST /getDocument`
#[throws]
pub fn get_document(ctx: &Context, body: &Map<String, Value>) -> Body {
    let db = ctx.session()?.database(body.str("database")?)?;
    let doc_info = body.object("document")?;
    let (collection, id) = (doc_info.str("collection")?, doc_info.str("id")?);
    let conn = db.read()?;
    let coll = existing_collection(&conn, collection)?;
    let Some(doc) = conn.get_document(&coll, &doc_id(id)?, false, false)? else {
        throw!(Error::NotFound(format!("Document '{collection}.{id}' not found")))
    };
    let mut props = document_properties(&conn, &doc)?;
    let props_dict = props.as_object_mut().unwrap();
    props_dict.insert("_id".into(), json!(id));
    // TODO: This should be the revision history, but litecore-ffi only exposes the current RevID.
    // (For a version vector that's the whole vector, which is close.)
    props_dict.insert("_revs".into(), json!(doc.revid().to_string()));
    return Some(props)
}

/// `POST /updateDatabase`
#[throws]
pub fn update_database(ctx: &Context, body: &Map<String, Value>) -> Body {
    let session = ctx.session()?;
    let db = session.database(body.str("database")?)?;
    let updates = objects(body.array("updates")?, "updates")?;
    let conn = db.write()?;
    conn.begin_transaction()?;
    // (Dropping `conn` without committing aborts the transaction.)
    for update in updates {
        let coll = existing_collection(&conn, update.str("collection")?)?;
        let id = doc_id(update.str("documentID")?)?;
        match update_type(update)? {
            UpdateType::Update => {
                let doc = match conn.get_document(&coll, &id, true, true)? {
                    Some(doc) => doc,
                    None      => c5_new_document(&db, &coll, Some(id.clone()))?,
                };
                let mut props = if doc.flags().contains(DocumentFlags::Deleted) {
                    Value::Object(Map::new())
                } else {
                    document_properties(&conn, &doc)?
                };
                apply_delta(&mut props, update, |url| {
                    let (content, content_type) = session.downloader.load_blob(url)?;
                    let digest = conn.put_blob(&content, Some(content_type.clone()), None)?;
                    Ok(blob_dict(digest, content.len(), &content_type))
                })?;
                doc.set_body(c5_json_to_fleece(&props.to_string())?)?;
                if !doc.save(&conn)? {
                    throw!(Error::Server(format!("Conflict saving document '{id}'")));
                }
            }
            UpdateType::Delete => { conn.delete_document_id(&coll, &id)?; }
            UpdateType::Purge  => { conn.purge_document_id(&coll, &id)?; }
        }
    }
    conn.commit_transaction()?;
    return None
}

/// `POST /snapshotDocuments`
#[throws]
pub fn snapshot_documents(ctx: &Context, body: &Map<String, Value>) -> Body {
    let session = ctx.session()?;
    let db = session.database(body.str("database")?)?;
    let conn = db.read()?;
    conn.begin_snapshot()?;
    let mut snapshot = Snapshot::new();
    for doc in objects(body.array("documents")?, "documents")? {
        let (collection, id) = (doc.str("collection")?, doc.str("id")?);
        let props = read_document(&conn, collection, id)?;
        snapshot.insert((collection.to_string(), id.to_string()), props);
    }
    let snapshot_id = uuid::Uuid::new_v4().to_string();
    lock(&session.snapshots).insert(snapshot_id.clone(), Arc::new(snapshot));
    return Some(json!({"id": snapshot_id}))
}

/// `POST /verifyDocuments`
#[throws]
pub fn verify_documents(ctx: &Context, body: &Map<String, Value>) -> Body {
    let session = ctx.session()?;
    let db = session.database(body.str("database")?)?;
    let snapshot_id = body.str("snapshot")?;
    let Some(snapshot) = lock(&session.snapshots).get(snapshot_id).cloned() else {
        bad_request!("Snapshot '{snapshot_id}' not found")
    };
    let changes = objects(body.array("changes")?, "changes")?;
    let conn = db.read()?;
    conn.begin_snapshot()?;
    let verifier = Verifier { session, conn: &conn };

    let mut verified = HashSet::new();
    for change in changes {
        let (collection, id) = (change.str("collection")?.to_string(), change.str("documentID")?.to_string());
        let typ = update_type(change)?;
        let key = (collection.clone(), id.clone());
        let snapshot_doc = match snapshot.get(&key) {
            Some(doc) => doc.as_ref(),
            None if typ == UpdateType::Update => None,
            None => bad_request!("Document '{id}' in '{collection}' is not in the snapshot"),
        };
        verified.insert(key);

        let current = read_document(&conn, &collection, &id)?;
        let failure = match typ {
            UpdateType::Update => {
                let mut expected = snapshot_doc.cloned().unwrap_or_else(|| Value::Object(Map::new()));
                apply_delta(&mut expected, change, |url| verifier.expected_blob(url))?;
                match current {
                    None => Some(failed(&id, &collection, "was not found")),
                    Some(current) => verifier.verify_properties(&id, &collection, &current, &expected),
                }
            }
            UpdateType::Delete => current.map(|_| failed(&id, &collection, "was not deleted")),
            UpdateType::Purge  => current.map(|_| failed(&id, &collection, "was not purged")),
        };
        if let Some(failure) = failure {
            return Some(failure)
        }
    }

    // Everything else in the snapshot should be unchanged:
    for ((collection, id), snapshot_doc) in snapshot.iter() {
        if verified.contains(&(collection.clone(), id.clone())) {
            continue;
        }
        let current = read_document(&conn, collection, id)?;
        let failure = match (current, snapshot_doc) {
            (Some(current), Some(expected)) => verifier.verify_properties(id, collection, &current, expected),
            (None, Some(_))                 => Some(failed(id, collection, "was not found")),
            (Some(_), None)                 => Some(failed(id, collection, "should not exist")),
            (None, None)                    => None,
        };
        if let Some(failure) = failure {
            return Some(failure)
        }
    }
    return Some(json!({"result": true}))
}

fn failed(id: &str, collection: &str, reason: &str) -> Value {
    return json!({"result": false, "description": format!("Document '{id}' in '{collection}' {reason}")})
}

struct Verifier<'a> {
    session: &'a Session,
    conn:    &'a C5Connection,
}

impl Verifier<'_> {
    /// The blob dict a test's blob URL should produce. (Unlike `/updateDatabase`, doesn't store it.)
    fn expected_blob(&self, url: &str) -> Result<Value> {
        let (content, content_type) = self.session.downloader.load_blob(url)?;
        return Ok(blob_dict(BlobDigest::compute(&content), content.len(), &content_type))
    }

    fn blob_exists(&self, blob: &Value) -> bool {
        let digest = blob.get("digest").and_then(Value::as_str).and_then(BlobDigest::from_base64);
        return digest.is_some_and(|d| matches!(self.conn.get_blob_metadata(d), Ok(Some(_))))
    }

    fn verify_properties(&self, id: &str, collection: &str, actual: &Value, expected: &Value) -> Option<Value> {
        let mismatch = compare(Some(actual), Some(expected), &|blob| self.blob_exists(blob))?;
        let path = &mismatch.path;
        let reason = if mismatch.missing_blob {
            format!("had non-existing blob at key '{path}'")
        } else {
            format!("had unexpected properties at key '{path}'")
        };
        let mut result = failed(id, collection, &reason);
        let dict = result.as_object_mut().unwrap();
        dict.insert("document".into(), actual.clone());
        if let Some(value) = path.get(actual) { dict.insert("actual".into(), value.clone()); }
        if let Some(value) = path.get(expected) { dict.insert("expected".into(), value.clone()); }
        return Some(result)
    }
}

/// `POST /runQuery`
#[throws]
pub fn query(ctx: &Context, body: &Map<String, Value>) -> Body {
    let db = ctx.session()?.database(body.str("database")?)?;
    let rows = run_query(&db, body.str("query")?)?;
    return Some(json!({"results": rows}))
}

/// Runs a N1QL query, returning each row as a JSON object keyed by column name.
#[throws]
fn run_query(db: &Arc<C5Database>, n1ql: &str) -> Vec<Value> {
    let query = db.create_query(n1ql.to_string())?;
    let receiver = Arc::new(RowCollector {
        columns: query.column_names(),
        rows: Mutex::new(Vec::new()),
    });
    query.execute(None, receiver.clone())?;
    let rows = std::mem::take(&mut *lock(&receiver.rows));
    return rows.into_iter().collect::<Result<_>>()?
}

struct RowCollector {
    columns: Vec<String>,
    rows:    Mutex<Vec<Result<Value>>>,
}

impl C5RowReceiver for RowCollector {
    fn row(&self, columns: Vec<C5RowValue>) -> bool {
        let row = self.columns.iter().zip(columns)
            .filter_map(|(name, value)| {
                let value = match value {
                    C5RowValue::Missing   => return None,
                    C5RowValue::Null      => Ok(Value::Null),
                    C5RowValue::Bool(b)   => Ok(json!(b)),
                    C5RowValue::Int(i)    => Ok(json!(i)),
                    C5RowValue::Float(f)  => Ok(json!(f)),
                    C5RowValue::String(s) => Ok(json!(s)),
                    C5RowValue::Data(d)   => {
                        use base64::Engine;
                        Ok(json!(base64::engine::general_purpose::STANDARD.encode(d)))
                    }
                    C5RowValue::Array(f) | C5RowValue::Dict(f) => fleece_to_json(&f, None),
                };
                Some(value.map(|v| (name.clone(), v)))
            })
            .collect::<Result<Map<String, Value>>>()
            .map(Value::Object);
        lock(&self.rows).push(row);
        return true
    }
}

/// `POST /performMaintenance`
#[throws]
pub fn perform_maintenance(ctx: &Context, body: &Map<String, Value>) -> Body {
    let db = ctx.session()?.database(body.str("database")?)?;
    let typ = match body.str("maintenanceType")?.to_ascii_lowercase().as_str() {
        "compact"        => MaintenanceType::Compact,
        "reindex"        => MaintenanceType::Reindex,
        "integritycheck" => MaintenanceType::IntegrityCheck,
        "optimize"       => MaintenanceType::Optimize,
        "fulloptimize"   => MaintenanceType::FullOptimize,
        other            => bad_request!("Invalid maintenance type '{other}'"),
    };
    db.perform_maintenance(typ)?;
    return None
}
