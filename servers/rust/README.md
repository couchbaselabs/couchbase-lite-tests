# Rust LiteCore Test Server

A TDK test server for the Rust implementation of LiteCore ([TouchDB5](https://github.com/couchbaselabs/TouchDB5)),
built on its `litecore-ffi` crate. It implements version 2 of the API in
[spec/api/api.yaml](../../spec/api/api.yaml).

Endpoints that need features LiteCore doesn't have yet panic with `todo!()`; the server catches the
panic and responds with HTTP **501** and a message saying what isn't implemented.

## Building

The crate gets LiteCore from `vendor/litecore` (gitignored). `scripts/build.sh` sets that up and
builds a release binary:

```bash
./scripts/build.sh --litecore /path/to/TouchDB5   # symlink an existing checkout
./scripts/build.sh --ref main                     # or clone TouchDB5 at a branch/tag
./scripts/build.sh                                # or reuse whatever vendor/litecore already is
```

After that, plain `cargo build` / `cargo test` work too. `.cargo/config.toml` repeats the SQLite
settings from LiteCore's own `.cargo/config.toml`, since cargo doesn't read a dependency's config.

## Running

```bash
target/release/testserver [--port <port>] [--files-dir <dir>]
```

The defaults are port 8080 and `$TMPDIR/CBL-Rust-TestServer`. As with the C server, a starting
server deletes the sessions in its files directory, so give each server on a host its own. Set
`RUST_LOG` (e.g. `RUST_LOG=info,Sync=debug`) to change what's logged.

`GET /` reports `"cbl": "couchbase-lite-c"`, because the TDK client only accepts known platform
names and LiteCore is closest to CBL-C. `additionalInfo` says it's really Rust LiteCore.

## Not implemented yet (501)

- `/startListener`, `/stopListener` (P2P)
- `/startMultipeerReplicator`, `/stopMultipeerReplicator`, `/getMultipeerReplicatorStatus`
- In `/startReplicator`: push/pull filters, conflict resolvers, `BEARER` auth, `pinnedServerCert` on
  `wss:` URLs, and `enableAutoPurge: false`

Other gaps that don't 501:

- `/getDocument` returns the current revision ID (the whole version vector) as `_revs`, not the
  revision history, since `litecore-ffi` doesn't expose it.
- Replication doesn't encrypt properties (the C server installs a test XOR encryptor).
