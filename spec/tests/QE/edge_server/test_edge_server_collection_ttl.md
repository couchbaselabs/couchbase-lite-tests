# Collection-Level TTL Tests (Edge Server)

This document describes the tests for collection-level document expiry (TTL) in Couchbase Lite Edge Server 1.2. Every document created or updated in a collection with a TTL gets an expiry of now + TTL and is purged once it expires.

The tests start Edge Server on an empty database `db` whose config sets the collection TTLs: `_default` and `store.carts` 10 seconds, `store.orders` 20 seconds, and `store.menu` with no TTL.

## test_ttl_on_named_collection

Test that a document written to a named collection with a TTL gets the collection's expiry and is purged after it.

1. Start Edge Server on an empty database `db` with `store.carts` TTL of 10 seconds.
2. Create a document `cart_1` in `store.carts` without an expiry.
3. Retrieve `cart_1` with `show_exp=true` and verify `_exp` is the write time + 10 seconds.
4. Poll for `cart_1` until it returns 404 shortly after its expiry.
