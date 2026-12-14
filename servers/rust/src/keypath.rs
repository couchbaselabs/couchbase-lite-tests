//! Key paths into JSON document properties (see the KeyPath grammar at the top of
//! `spec/api/api.yaml`), the `updatedProperties`/`removedProperties`/`updatedBlobs` delta that
//! `/updateDatabase` and `/verifyDocuments` apply, and the comparison `/verifyDocuments` does.

use crate::error::{Error, JsonObject, Result};
use crate::bad_request;
use culpa::{throw, throws};
use serde_json::{Map, Value};
use std::fmt::{Display, Formatter, Write};


/// One component of a key path.
#[derive(Clone, Debug, PartialEq)]
pub enum PathItem {
    Key(String),
    Index(usize),
}

/// A parsed key path, like `foo.bar[1].baz`.
#[derive(Clone, Debug, Default, PartialEq)]
pub struct KeyPath(pub Vec<PathItem>);

impl KeyPath {
    #[throws]
    pub fn parse(path: &str) -> KeyPath {
        let fail = |why: &str| Error::Request(format!("Invalid key path '{path}': {why}"));
        let chars: Vec<char> = path.chars().collect();
        if chars.is_empty() {
            throw!(fail("empty key path"));
        }
        let mut items = Vec::new();
        let mut i = 0;
        if chars[0] == '$' {
            if chars.get(1) != Some(&'.') {
                throw!(fail("'$' prefix is not followed by '.'"));
            }
            i = 1;
        } else if chars[0] == '.' {
            throw!(fail("key path cannot start with '.'"));
        }
        let mut first = true;
        while i < chars.len() {
            if chars[i] == '[' {
                let start = i + 1;
                let Some(len) = chars[start..].iter().position(|&c| c == ']') else {
                    throw!(fail("missing ']'"))
                };
                let digits: String = chars[start .. start + len].iter().collect();
                if digits.is_empty() || !digits.chars().all(|c| c.is_ascii_digit()) {
                    throw!(fail("invalid array index"));
                }
                items.push(PathItem::Index(digits.parse().map_err(|_| fail("invalid array index"))?));
                i = start + len + 1;
            } else if chars[i] == '.' || first {
                if chars[i] == '.' { i += 1; }
                let mut key = String::new();
                while i < chars.len() && chars[i] != '.' && chars[i] != '[' {
                    match chars[i] {
                        ']'  => throw!(fail("unescaped ']'")),
                        '\\' => {
                            let Some(&c) = chars.get(i + 1) else { throw!(fail("dangling '\\'")) };
                            key.push(c);
                            i += 2;
                        }
                        c    => { key.push(c); i += 1; }
                    }
                }
                if key.is_empty() {
                    throw!(fail("empty key"));
                }
                items.push(PathItem::Key(key));
            } else {
                throw!(fail(&format!("unexpected character '{}' at index {i}", chars[i])));
            }
            first = false;
        }
        return KeyPath(items)
    }

    /// Returns the value at this path, if any.
    pub fn get<'v>(&self, root: &'v Value) -> Option<&'v Value> {
        let mut value = root;
        for item in &self.0 {
            value = match item {
                PathItem::Key(k)   => value.as_object()?.get(k)?,
                PathItem::Index(i) => value.as_array()?.get(*i)?,
            };
        }
        return Some(value)
    }

    /// Stores a value at this path, creating missing parent dicts/arrays and padding arrays
    /// with nulls as needed. Fails if a parent exists but has the wrong type.
    #[throws]
    pub fn set(&self, root: &mut Value, new_value: Value) {
        let mismatch = |what: &str| Error::Request(format!("Mismatch type between key path and value (not {what} value): {self}"));
        let mut value = root;
        for (n, item) in self.0.iter().enumerate() {
            let next = self.0.get(n + 1);
            let slot: &mut Value = match item {
                PathItem::Key(k) => {
                    let dict = value.as_object_mut().ok_or_else(|| mismatch("dict"))?;
                    dict.entry(k.clone()).or_insert(Value::Null)
                }
                PathItem::Index(i) => {
                    let array = value.as_array_mut().ok_or_else(|| mismatch("array"))?;
                    if array.len() <= *i {
                        array.resize(*i + 1, Value::Null);
                    }
                    &mut array[*i]
                }
            };
            match next {
                None => {
                    *slot = new_value;
                    return
                }
                Some(next) => {
                    if slot.is_null() {
                        *slot = match next {
                            PathItem::Key(_)   => Value::Object(Map::new()),
                            PathItem::Index(_) => Value::Array(Vec::new()),
                        };
                    }
                    value = slot;
                }
            }
        }
    }

    /// Removes the value at this path. Does nothing if there isn't one.
    pub fn remove(&self, root: &mut Value) {
        let Some((last, parents)) = self.0.split_last() else { return };
        let mut value = root;
        for item in parents {
            let next = match item {
                PathItem::Key(k)   => value.as_object_mut().and_then(|d| d.get_mut(k)),
                PathItem::Index(i) => value.as_array_mut().and_then(|a| a.get_mut(*i)),
            };
            let Some(next) = next else { return };
            value = next;
        }
        match last {
            PathItem::Key(k) => {
                if let Some(dict) = value.as_object_mut() { dict.shift_remove(k); }
            }
            PathItem::Index(i) => {
                if let Some(array) = value.as_array_mut() && *i < array.len() { array.remove(*i); }
            }
        }
    }
}

impl Display for KeyPath {
    fn fmt(&self, f: &mut Formatter<'_>) -> std::fmt::Result {
        for (n, item) in self.0.iter().enumerate() {
            match item {
                PathItem::Key(k) => {
                    if n > 0 { f.write_char('.')?; }
                    for c in k.chars() {
                        if matches!(c, '.' | '[' | ']' | '\\') { f.write_char('\\')?; }
                        f.write_char(c)?;
                    }
                }
                PathItem::Index(i) => write!(f, "[{i}]")?,
            }
        }
        return Ok(())
    }
}


/// Applies the `removedProperties`, `updatedProperties` and `updatedBlobs` of a
/// `DatabaseUpdateItem` to document properties, in that order.
/// `make_blob` turns a blob URL into the blob's metadata dict.
#[throws]
pub fn apply_delta(props: &mut Value,
                   delta: &Map<String, Value>,
                   mut make_blob: impl FnMut(&str) -> Result<Value>)
{
    for path in delta.opt_strings("removedProperties")?.unwrap_or_default() {
        KeyPath::parse(&path)?.remove(props);
    }
    for update in delta.opt_array("updatedProperties")?.map(Vec::as_slice).unwrap_or_default() {
        let Some(update) = update.as_object() else {
            bad_request!("Items of 'updatedProperties' must be objects")
        };
        for (path, value) in update {
            KeyPath::parse(path)?.set(props, value.clone())?;
        }
    }
    for (path, url) in delta.opt_object("updatedBlobs")?.into_iter().flatten() {
        let Some(url) = url.as_str() else { bad_request!("Values of 'updatedBlobs' must be URL strings") };
        let blob = make_blob(url)?;
        KeyPath::parse(path)?.set(props, blob)?;
    }
}


/// True if a JSON value is a blob's metadata dict.
pub fn is_blob(value: &Value) -> bool {
    return value.get("@type").and_then(Value::as_str) == Some("blob")
}

/// Why two values compared unequal: the path where they differ, and whether it's because a blob
/// is missing from the database.
pub struct Mismatch {
    pub path: KeyPath,
    pub missing_blob: bool,
}

/// Compares two JSON values (`actual` from the database, `expected` from the test). Numbers
/// compare by value, so `1` equals `1.0`. Where both sides have a blob, `blob_exists` is asked
/// whether the actual blob's content is in the database.
pub fn compare(actual: Option<&Value>,
               expected: Option<&Value>,
               blob_exists: &dyn Fn(&Value) -> bool) -> Option<Mismatch>
{
    let mut path = Vec::new();
    let mut missing_blob = false;
    if values_equal(actual, expected, blob_exists, &mut path, &mut missing_blob) {
        return None
    }
    path.reverse();
    return Some(Mismatch{path: KeyPath(path), missing_blob})
}

/// On mismatch, `path` gets the path to it, innermost item first.
fn values_equal(a: Option<&Value>,
                b: Option<&Value>,
                blob_exists: &dyn Fn(&Value) -> bool,
                path: &mut Vec<PathItem>,
                missing_blob: &mut bool) -> bool
{
    let (Some(a), Some(b)) = (a, b) else { return a.is_none() && b.is_none() };
    return match (a, b) {
        (Value::Number(x), Value::Number(y)) => {
            if let (Some(x), Some(y)) = (x.as_i64(), y.as_i64()) { x == y }
            else if let (Some(x), Some(y)) = (x.as_u64(), y.as_u64()) { x == y }
            else { x.as_f64() == y.as_f64() }
        }
        (Value::Object(x), Value::Object(y)) => {
            if is_blob(a) || is_blob(b) {
                // Blobs compare as a whole; the mismatch is reported at the blob, not inside it.
                let mut ignored = (Vec::new(), false);
                if !dicts_equal(x, y, blob_exists, &mut ignored.0, &mut ignored.1) {
                    return false
                }
                if !blob_exists(a) {
                    *missing_blob = true;
                    return false
                }
                true
            } else {
                dicts_equal(x, y, blob_exists, path, missing_blob)
            }
        }
        (Value::Array(x), Value::Array(y)) => {
            if x.len() != y.len() { return false }
            for (i, (xi, yi)) in x.iter().zip(y).enumerate() {
                if !values_equal(Some(xi), Some(yi), blob_exists, path, missing_blob) {
                    path.push(PathItem::Index(i));
                    return false
                }
            }
            true
        }
        _ => a == b,
    }
}

fn dicts_equal(a: &Map<String, Value>,
               b: &Map<String, Value>,
               blob_exists: &dyn Fn(&Value) -> bool,
               path: &mut Vec<PathItem>,
               missing_blob: &mut bool) -> bool
{
    for key in a.keys().chain(b.keys().filter(|k| !a.contains_key(*k))) {
        if !values_equal(a.get(key), b.get(key), blob_exists, path, missing_blob) {
            path.push(PathItem::Key(key.clone()));
            return false
        }
    }
    return true
}


#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn parse() {
        assert_eq!(KeyPath::parse("name.last").unwrap().0,
                   vec![PathItem::Key("name".into()), PathItem::Key("last".into())]);
        assert_eq!(KeyPath::parse("$.a[3].b\\.c").unwrap().0,
                   vec![PathItem::Key("a".into()), PathItem::Index(3), PathItem::Key("b.c".into())]);
        assert_eq!(KeyPath::parse("[0]").unwrap().0, vec![PathItem::Index(0)]);
        for bad in ["", ".a", "$a", "a[x]", "a[1", "a..b", "a]"] {
            assert!(KeyPath::parse(bad).is_err(), "{bad} should not parse");
        }
    }

    #[test]
    fn set_and_remove() {
        let mut doc = json!({"name": {"first": "John"}, "addresses": [{"city": "SF"}, {"city": "PA"}]});
        KeyPath::parse("name.last").unwrap().set(&mut doc, json!("Tiger")).unwrap();
        KeyPath::parse("addresses[3].city").unwrap().set(&mut doc, json!("SM")).unwrap();
        KeyPath::parse("phones[1]").unwrap().set(&mut doc, json!("650")).unwrap();
        assert!(KeyPath::parse("name.first.value").unwrap().set(&mut doc, json!(1)).is_err());
        assert_eq!(doc, json!({"name": {"first": "John", "last": "Tiger"},
                               "addresses": [{"city": "SF"}, {"city": "PA"}, null, {"city": "SM"}],
                               "phones": [null, "650"]}));
        KeyPath::parse("addresses[2]").unwrap().remove(&mut doc);
        KeyPath::parse("name.first").unwrap().remove(&mut doc);
        KeyPath::parse("nope.nada").unwrap().remove(&mut doc);
        assert_eq!(doc, json!({"name": {"last": "Tiger"},
                               "addresses": [{"city": "SF"}, {"city": "PA"}, {"city": "SM"}],
                               "phones": [null, "650"]}));
    }

    #[test]
    fn comparison() {
        let yes = |_: &Value| true;
        let a = json!({"x": 1, "y": [1, {"z": 2.0}]});
        assert!(compare(Some(&a), Some(&json!({"x": 1.0, "y": [1, {"z": 2}]})), &yes).is_none());
        let m = compare(Some(&a), Some(&json!({"x": 1, "y": [1, {"z": 3}]})), &yes).unwrap();
        assert_eq!(m.path.to_string(), "y[1].z");
        let m = compare(Some(&a), Some(&json!({"x": 1, "y": [1, {"z": 2}], "w": 0})), &yes).unwrap();
        assert_eq!(m.path.to_string(), "w");
    }
}
