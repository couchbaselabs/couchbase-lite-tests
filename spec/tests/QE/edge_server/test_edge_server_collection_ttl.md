# Collection-Level TTL Tests (Edge Server)

This document describes the tests for collection-level document expiry (TTL) in Couchbase Lite Edge Server 1.2. Every document created or updated in a collection with a TTL gets an expiry of now + TTL and is purged once it expires.

The tests start Edge Server on an empty database `db` whose config sets the collection TTLs: `_default` and `store.carts` 10 seconds, `store.orders` 20 seconds, and `store.menu` with no TTL.

## test_ttl_on_named_collection

Test that a document written to a named collection with a TTL gets the collection's expiry and is purged after it.

1. Start Edge Server on an empty database `db` with `store.carts` TTL of 10 seconds.
2. Create a document `cart_1` in `store.carts` without an expiry.
3. Retrieve `cart_1` with `show_exp=true` and verify `_exp` is the write time + 10 seconds.
4. Poll for `cart_1` until it returns 404 shortly after its expiry.

## test_ttl_on_default_collection

Test that a document written to the `_default` collection with a TTL gets the collection's expiry and is purged after it.

1. Start Edge Server on an empty database `db` with `_default` TTL of 10 seconds.
2. Create a document `doc_1` in `_default` without an expiry.
3. Retrieve `doc_1` with `show_exp=true` and verify `_exp` is the write time + 10 seconds.
4. Poll for `doc_1` until it returns 404 shortly after its expiry.

## test_different_ttls_in_one_database

Test that collections in one database apply their own TTLs, and each document is purged at its own expiry.

1. Start Edge Server on an empty database `db` with `store.carts` TTL of 10 seconds and `store.orders` TTL of 20 seconds.
2. Create a document `cart_1` in `store.carts` and a document `order_1` in `store.orders`, without an expiry.
3. Retrieve both with `show_exp=true` and verify `cart_1` expires at its write time + 10 seconds and `order_1` at its write time + 20 seconds.
4. Poll for `cart_1` until it returns 404 shortly after its expiry, and verify `order_1` is still present.
5. Poll for `order_1` until it returns 404 shortly after its expiry.

## test_collection_without_ttl

Test that a document in a collection with no TTL gets no expiry and is not purged, while other collections in the database have TTLs.

1. Start Edge Server on an empty database `db` with `store.menu` having no TTL.
2. Create a document `menu_1` in `store.menu` without an expiry.
3. Retrieve `menu_1` with `show_exp=true` and verify it has no `_exp`.
4. Wait 25 seconds, past the longest TTL in the database (20 seconds) plus the purge slack.
5. Verify `menu_1` is still present.

## test_ttl_zero_in_config

Test that a collection TTL of 0 in the config is treated as no TTL.

1. Start Edge Server on an empty database `db` with `store.carts` TTL of 0.
2. Create a document `cart_1` in `store.carts` without an expiry.
3. Retrieve `cart_1` with `show_exp=true` and verify it has no `_exp`.
4. Wait 15 seconds, past the 10-second TTL `store.carts` has in the base config plus the purge slack.
5. Verify `cart_1` is still present.
