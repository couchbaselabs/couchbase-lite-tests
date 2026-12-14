//! The error type returned by request handlers, and helpers for picking apart JSON request bodies.

use litecore_ffi::api::C5Error;
use serde_json::{json, Map, Value};
use std::fmt::{Display, Formatter};


/// An error that a handler responds with. See "components/responses/Error" in `spec/api/api.yaml`.
#[derive(Debug)]
pub enum Error {
    /// The request was invalid: 400, domain TESTSERVER.
    Request(String),
    /// Something wasn't found (only for endpoints whose spec calls for 404): domain TESTSERVER.
    NotFound(String),
    /// The test server itself failed: 500, domain TESTSERVER.
    Server(String),
    /// An error from LiteCore: 400, domain CBL.
    LiteCore(C5Error),
}

pub type Result<T, E = Error> = std::result::Result<T, E>;

impl Error {
    pub fn status(&self) -> u16 {
        match self {
            Error::Request(_) | Error::LiteCore(_) => 400,
            Error::NotFound(_)                     => 404,
            Error::Server(_)                       => 500,
        }
    }

    pub fn to_json(&self) -> Value {
        return match self {
            Error::LiteCore(e) => json!({
                "domain": "CBL",
                "code": e.code as i32,
                "message": e.message,
            }),
            Error::Request(msg) | Error::NotFound(msg) | Error::Server(msg) => json!({
                "domain": "TESTSERVER",
                "code": self.status(),
                "message": msg,
            }),
        }
    }
}

impl Display for Error {
    fn fmt(&self, f: &mut Formatter<'_>) -> std::fmt::Result {
        match self {
            Error::LiteCore(e)  => write!(f, "LiteCore error {:?}: {}", e.code, e.message),
            Error::Request(msg) | Error::NotFound(msg) | Error::Server(msg) => f.write_str(msg),
        }
    }
}

impl From<C5Error> for Error {
    fn from(e: C5Error) -> Self { Error::LiteCore(e) }
}

impl From<litecore::error::Error> for Error {
    fn from(e: litecore::error::Error) -> Self { Error::LiteCore(e.into()) }
}

impl From<litecore::fleece::Error> for Error {
    fn from(e: litecore::fleece::Error) -> Self { Error::LiteCore(e.into()) }
}

impl From<serde_json::Error> for Error {
    fn from(e: serde_json::Error) -> Self { Error::Request(format!("Invalid JSON: {e}")) }
}

impl From<std::io::Error> for Error {
    fn from(e: std::io::Error) -> Self { Error::Server(format!("I/O error: {e}")) }
}

/// Returns early with an `Error::Request` built from a format string.
#[macro_export]
macro_rules! bad_request {
    ($($arg:tt)*) => { culpa::throw!($crate::error::Error::Request(format!($($arg)*))) };
}


/// Typed accessors for the properties of a JSON request object.
/// A property whose value is JSON `null` counts as missing.
pub trait JsonObject {
    fn get_opt(&self, key: &str) -> Option<&Value>;

    fn required(&self, key: &str) -> Result<&Value> {
        return self.get_opt(key).ok_or_else(|| Error::Request(format!("Missing property '{key}'")))
    }

    fn str(&self, key: &str) -> Result<&str> {
        return self.required(key)?.as_str()
            .ok_or_else(|| Error::Request(format!("Property '{key}' must be a string")))
    }

    fn opt_str(&self, key: &str) -> Result<Option<&str>> {
        return self.get_opt(key).map(|v| v.as_str()
            .ok_or_else(|| Error::Request(format!("Property '{key}' must be a string"))))
            .transpose()
    }

    fn bool_or(&self, key: &str, default: bool) -> Result<bool> {
        return self.get_opt(key).map(|v| v.as_bool()
            .ok_or_else(|| Error::Request(format!("Property '{key}' must be a boolean"))))
            .transpose()
            .map(|b| b.unwrap_or(default))
    }

    fn object(&self, key: &str) -> Result<&Map<String, Value>> {
        return self.required(key)?.as_object()
            .ok_or_else(|| Error::Request(format!("Property '{key}' must be an object")))
    }

    fn opt_object(&self, key: &str) -> Result<Option<&Map<String, Value>>> {
        return self.get_opt(key).map(|v| v.as_object()
            .ok_or_else(|| Error::Request(format!("Property '{key}' must be an object"))))
            .transpose()
    }

    fn array(&self, key: &str) -> Result<&Vec<Value>> {
        return self.required(key)?.as_array()
            .ok_or_else(|| Error::Request(format!("Property '{key}' must be an array")))
    }

    fn opt_array(&self, key: &str) -> Result<Option<&Vec<Value>>> {
        return self.get_opt(key).map(|v| v.as_array()
            .ok_or_else(|| Error::Request(format!("Property '{key}' must be an array"))))
            .transpose()
    }

    fn strings(&self, key: &str) -> Result<Vec<String>> {
        return string_list(self.array(key)?, key)
    }

    fn opt_strings(&self, key: &str) -> Result<Option<Vec<String>>> {
        return self.opt_array(key)?.map(|a| string_list(a, key)).transpose()
    }
}

impl JsonObject for Map<String, Value> {
    fn get_opt(&self, key: &str) -> Option<&Value> {
        return self.get(key).filter(|v| !v.is_null())
    }
}

impl JsonObject for Value {
    fn get_opt(&self, key: &str) -> Option<&Value> {
        return self.get(key).filter(|v| !v.is_null())
    }
}

fn string_list(array: &[Value], key: &str) -> Result<Vec<String>> {
    return array.iter()
        .map(|v| v.as_str().map(str::to_string)
            .ok_or_else(|| Error::Request(format!("Items of '{key}' must be strings"))))
        .collect()
}

/// Checks that a request body is a JSON object.
pub fn as_object(body: &Value) -> Result<&Map<String, Value>> {
    return body.as_object().ok_or_else(|| Error::Request("Request body is not a JSON object".into()))
}
