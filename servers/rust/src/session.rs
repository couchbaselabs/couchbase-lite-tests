//! Test sessions, and the LiteCore objects (databases, replicators, snapshots) each one owns.

use crate::bad_request;
use crate::download::Downloader;
use crate::error::Error;
use crate::replication::ReplicatorEntry;
use culpa::{throw, throws};
use litecore::db::CollectionID;
use litecore_ffi::api::database::{c5_copy_database, c5_database_exists, c5_delete_database, c5_open_database, C5Database};
use litecore_ffi::api::database_config::{c5_default_database_config, C5DatabaseConfig};
use serde_json::Value;
use std::collections::HashMap;
use std::panic::AssertUnwindSafe;
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex, MutexGuard};
use tracing::{info, warn};


/// Locks a mutex, ignoring poisoning. (A handler that panics, e.g. at a `todo!()`, poisons any
/// mutex it holds; the state it guards is still usable.)
pub fn lock<T>(mutex: &Mutex<T>) -> MutexGuard<'_, T> {
    return mutex.lock().unwrap_or_else(|e| e.into_inner())
}


/// The documents captured by `/snapshotDocuments`: (collection, docID) -> properties,
/// or `None` if the document didn't exist.
pub type Snapshot = HashMap<(String, String), Option<Value>>;


/// A test session, created by `/newSession`. Owns everything the client creates.
pub struct Session {
    pub id:          String,
    /// Directory holding this session's databases.
    directory:       PathBuf,
    pub downloader:  Arc<Downloader>,
    databases:       Mutex<HashMap<String, Arc<C5Database>>>,
    pub replicators: Mutex<HashMap<String, Arc<ReplicatorEntry>>>,
    pub snapshots:   Mutex<HashMap<String, Arc<Snapshot>>>,
}

impl Session {
    #[throws]
    pub fn new(id: &str, sessions_dir: &Path, downloader: Arc<Downloader>) -> Session {
        let directory = sessions_dir.join(id);
        if directory.exists() {
            std::fs::remove_dir_all(&directory)?;
        }
        std::fs::create_dir_all(&directory)?;
        info!("Session directory created at {}", directory.display());
        return Session {
            id: id.to_string(),
            directory,
            downloader,
            databases: Default::default(),
            replicators: Default::default(),
            snapshots: Default::default(),
        }
    }

    /// Stops all replicators, deletes all databases, and forgets all snapshots.
    #[throws]
    pub fn reset(&self) {
        let replicators: Vec<_> = lock(&self.replicators).drain().map(|(_, r)| r).collect();
        for repl in replicators {
            // Don't let one misbehaving replicator keep the session from resetting.
            if std::panic::catch_unwind(AssertUnwindSafe(|| repl.stop())).is_err() {
                warn!("Panic stopping a replicator during reset; continuing");
            }
        }
        lock(&self.snapshots).clear();
        let databases: Vec<_> = lock(&self.databases).drain().collect();
        for (name, db) in databases {
            info!("Deleting database '{name}'");
            db.close_and_delete()?;
        }
    }

    /// Looks up an open database by name.
    #[throws]
    pub fn database(&self, name: &str) -> Arc<C5Database> {
        let Some(db) = lock(&self.databases).get(name).cloned() else {
            bad_request!("Database '{name}' not found")
        };
        return db
    }

    fn database_config(&self) -> C5DatabaseConfig {
        let mut config = c5_default_database_config();
        config.directory = self.directory.display().to_string();
        config.create = true;
        config.writeable = true;
        config.upgradeable = true;  // datasets may have been made by older versions of CBL
        return config
    }

    #[throws]
    fn check_new_database(&self, name: &str) {
        if name.is_empty() {
            bad_request!("Database name cannot be empty");
        }
        if lock(&self.databases).contains_key(name) {
            bad_request!("Database '{name}' has already been created");
        }
        let dir = self.directory.display().to_string();
        if c5_database_exists(name, &dir) {
            c5_delete_database(name, &dir)?;
        }
    }

    /// Creates an empty database containing the given collections.
    #[throws]
    pub fn create_database(&self, name: &str, collections: &[String]) {
        self.check_new_database(name)?;
        let db = c5_open_database(name, self.database_config())?;
        if !collections.is_empty() {
            let conn = db.write()?;
            for coll in collections {
                conn.create_collection(&parse_collection(coll)?)?;
            }
        }
        info!("Created database '{name}' with collections {collections:?}");
        lock(&self.databases).insert(name.to_string(), db);
    }

    /// Creates a database by copying a prebuilt one from a dataset: a zip file named
    /// `{dbname}.cblite2.zip` containing the database directory `{dbname}.cblite2`.
    #[throws]
    pub fn create_database_from_dataset(&self, name: &str, url: &str) {
        self.check_new_database(name)?;
        let zip_path = self.downloader.download(url)?;
        let file_name = zip_path.file_name().unwrap().to_string_lossy();
        let Some(dataset) = file_name.strip_suffix(".cblite2.zip") else {
            bad_request!("Dataset URL must end with '.cblite2.zip': {url}")
        };
        // Extract next to the download, so it's cached along with it. (Copying doesn't modify it.)
        let extracted_dir = zip_path.with_file_name("extracted");
        let source = extracted_dir.join(format!("{dataset}.cblite2"));
        if !source.exists() {
            crate::download::unzip(&zip_path, &extracted_dir)?;
            if !source.exists() {
                throw!(Error::Server(format!("Dataset zip {url} doesn't contain {dataset}.cblite2")));
            }
        }
        c5_copy_database(&source.display().to_string(), name, self.database_config())?;
        let db = c5_open_database(name, self.database_config())?;
        info!("Created database '{name}' from dataset {url}");
        lock(&self.databases).insert(name.to_string(), db);
    }
}

impl Drop for Session {
    fn drop(&mut self) {
        if let Err(e) = self.reset() {
            warn!("Error cleaning up session {}: {e}", self.id);
        }
        _ = std::fs::remove_dir_all(&self.directory);
    }
}


/// Parses a collection name, `scope.name` or just `name` (in the default scope.)
#[throws]
pub fn parse_collection(name: &str) -> CollectionID {
    return CollectionID::parse(name)
        .map_err(|_| Error::Request(format!("Invalid collection name '{name}'")))?
}

/// The fully qualified `scope.name` form of a collection ID.
pub fn collection_full_name(id: &CollectionID) -> String {
    return format!("{}.{}", id.scope(), id.name())
}
