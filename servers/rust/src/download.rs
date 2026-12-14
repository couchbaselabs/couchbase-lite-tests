//! Downloading (and caching) datasets and blobs, which API v2 identifies by URL.

use crate::bad_request;
use crate::error::Error;
use crate::session::lock;
use culpa::{throw, throws};
use std::collections::hash_map::DefaultHasher;
use std::fs::File;
use std::hash::{Hash, Hasher};
use std::io::Read;
use std::path::{Path, PathBuf};
use std::sync::Mutex;
use tracing::info;


/// Downloads files into a cache directory that outlives sessions.
pub struct Downloader {
    directory: PathBuf,
    mutex:     Mutex<()>,     // serializes downloads, so two requests don't fetch the same file
}

impl Downloader {
    pub fn new(directory: PathBuf) -> Self {
        Self { directory, mutex: Mutex::new(()) }
    }

    /// Returns the path of a local copy of the file at `url`, downloading it if necessary.
    #[throws]
    pub fn download(&self, url: &str) -> PathBuf {
        let file_name = url.split(['?', '#']).next().unwrap_or_default()
            .rsplit('/').next().unwrap_or_default();
        if file_name.is_empty() {
            bad_request!("URL has no file name: {url}");
        }
        let mut hasher = DefaultHasher::new();
        url.hash(&mut hasher);
        let path = self.directory.join(format!("{:016x}", hasher.finish())).join(file_name);

        let _lock = lock(&self.mutex);
        if path.exists() {
            return path
        }
        info!("Downloading {url}");
        std::fs::create_dir_all(path.parent().unwrap())?;
        let response = match ureq::get(url).call() {
            Ok(response) => response,
            Err(ureq::Error::StatusCode(404)) => bad_request!("File not found at {url}"),
            Err(e) => throw!(Error::Server(format!("Couldn't download {url}: {e}"))),
        };
        let tmp_path = path.with_extension("partial");
        let mut reader = response.into_body().into_with_config().limit(u64::MAX).reader();
        let mut out = File::create(&tmp_path)?;
        std::io::copy(&mut reader, &mut out)
            .map_err(|e| Error::Server(format!("Couldn't download {url}: {e}")))?;
        std::fs::rename(&tmp_path, &path)?;
        return path
    }

    /// Fetches a blob's content and MIME type. If the URL's file is a zip, the blob is the
    /// (single) file inside it. The type is "image/jpeg" for `.jpg` files, else
    /// "application/octet-stream".
    #[throws]
    pub fn load_blob(&self, url: &str) -> (Vec<u8>, String) {
        let path = self.download(url)?;
        let mut name = path.file_name().unwrap().to_string_lossy().to_string();
        let mut content = Vec::new();
        if let Some(unzipped_name) = name.strip_suffix(".zip") {
            let mut archive = zip::ZipArchive::new(File::open(&path)?).map_err(zip_error)?;
            let mut entry = archive.by_index(0).map_err(zip_error)?;
            entry.read_to_end(&mut content)?;
            name = unzipped_name.to_string();
        } else {
            File::open(&path)?.read_to_end(&mut content)?;
        }
        let content_type = if name.ends_with(".jpg") { "image/jpeg" } else { "application/octet-stream" };
        return (content, content_type.to_string())
    }
}

/// Extracts a zip archive into a directory.
#[throws]
pub fn unzip(zip_path: &Path, into_dir: &Path) {
    let mut archive = zip::ZipArchive::new(File::open(zip_path)?).map_err(zip_error)?;
    archive.extract(into_dir).map_err(zip_error)?;
}

fn zip_error(e: zip::result::ZipError) -> Error {
    return Error::Server(format!("Zip error: {e}"))
}
