# Collection-Level TTL Tests (Edge Server)

This document describes the tests for collection-level document expiry (TTL) in Couchbase Lite Edge Server 1.2. Every document created or updated in a collection with a TTL gets an expiry of now + TTL and is purged once it expires.

The tests start Edge Server on an empty database `db` whose config sets the collection TTLs: `_default` and `store.carts` 10 seconds, `store.orders` 20 seconds, and `store.menu` with no TTL.

## test_named_collection_ttl

Test that a document written to a named collection with a TTL gets the collection's expiry and is purged after it.

1. Start Edge Server on an empty database `db` with `store.carts` TTL of 10 seconds.
2. Create a document `cart_1` in `store.carts` without an expiry.
3. Retrieve `cart_1` with `show_exp=true` and verify `_exp` is the write time + 10 seconds.
4. Poll for `cart_1` until it returns 404 shortly after its expiry.

## test_default_collection_ttl

Test that a document written to the `_default` collection with a TTL gets the collection's expiry and is purged after it.

1. Start Edge Server on an empty database `db` with `_default` TTL of 10 seconds.
2. Create a document `doc_1` in `_default` without an expiry.
3. Retrieve `doc_1` with `show_exp=true` and verify `_exp` is the write time + 10 seconds.
4. Poll for `doc_1` until it returns 404 shortly after its expiry.

## test_different_ttls

Test that collections in one database apply their own TTLs, and each document is purged at its own expiry.

1. Start Edge Server on an empty database `db` with `store.carts` TTL of 10 seconds and `store.orders` TTL of 20 seconds.
2. Create a document `cart_1` in `store.carts` and a document `order_1` in `store.orders`, without an expiry.
3. Retrieve both with `show_exp=true` and verify `cart_1` expires at its write time + 10 seconds and `order_1` at its write time + 20 seconds.
4. Poll for `cart_1` until it returns 404 shortly after its expiry, and verify `order_1` is still present.
5. Poll for `order_1` until it returns 404 shortly after its expiry.

## test_no_ttl_collection

Test that a document in a collection with no TTL gets no expiry and is not purged, while other collections in the database have TTLs.

1. Start Edge Server on an empty database `db` with `store.menu` having no TTL.
2. Create a document `menu_1` in `store.menu` without an expiry.
3. Retrieve `menu_1` with `show_exp=true` and verify `_exp` is 0 (no expiry).
4. Wait 25 seconds, past the longest TTL in the database (20 seconds) plus the purge slack.
5. Verify `menu_1` is still present.

## test_ttl_zero

Test that a collection TTL of 0 in the config is rejected: a collection with no TTL leaves out the `ttl` key, and a TTL must be in the range 2-1000000000000 seconds.

1. Start Edge Server on an empty database `db` with `store.carts` TTL of 0, and verify it fails to start with an error that `ttl` must be in the range 2-1000000000000.

## test_put_no_expiry

Test that a document created via PUT without an expiry gets the collection TTL, and that the PUT response has no `expires` field.

1. Start Edge Server on an empty database `db` with `store.carts` TTL of 10 seconds.
2. Create a document `cart_1` in `store.carts` without an expiry and verify the response has no `expires` field.
3. Retrieve `cart_1` with `show_exp=true` and verify `_exp` is the write time + 10 seconds.

## test_post_no_expiry

Test that a document created via POST with an auto-generated ID and no expiry gets the collection TTL.

1. Start Edge Server on an empty database `db` with `store.carts` TTL of 10 seconds.
2. Create a document in `store.carts` via POST without an expiry, and note its generated ID.
3. Retrieve the document with `show_exp=true` and verify `_exp` is the write time + 10 seconds.

## test_update_resets_expiry

Test that updating a document without an expiry resets its expiry to the update time + the collection TTL.

1. Start Edge Server on an empty database `db` with `store.orders` TTL of 20 seconds.
2. Create a document `order_1` in `store.orders` without an expiry.
3. Wait 10 seconds, then update `order_1` without an expiry.
4. Retrieve `order_1` with `show_exp=true` and verify `_exp` is the update time + 20 seconds.
5. Wait until 5 seconds past the original expiry and verify `order_1` is still present.
6. Poll for `order_1` until it returns 404 shortly after its new expiry.

## test_same_body_update_resets_expiry

Test that updating a document with an unchanged body still resets its expiry to the update time + the collection TTL.

1. Start Edge Server on an empty database `db` with `store.orders` TTL of 20 seconds.
2. Create a document `order_1` in `store.orders` without an expiry.
3. Wait 10 seconds, then update `order_1` with the same body and without an expiry.
4. Retrieve `order_1` with `show_exp=true` and verify `_exp` is the update time + 20 seconds.
5. Wait until 5 seconds past the original expiry and verify `order_1` is still present.
6. Poll for `order_1` until it returns 404 shortly after its new expiry.

## test_ttl_param_shorter

Test that a `ttl` query parameter shorter than the collection TTL is applied as given.

1. Start Edge Server on an empty database `db` with `store.orders` TTL of 20 seconds.
2. Create a document `order_1` in `store.orders` with `?ttl=5` and verify the response's `expires` is the write time + 5 seconds.
3. Retrieve `order_1` with `show_exp=true` and verify `_exp` is the write time + 5 seconds.
4. Poll for `order_1` until it returns 404 shortly after its expiry.

## test_ttl_param_capped

Test that a `ttl` query parameter longer than the collection TTL is capped at the collection TTL.

1. Start Edge Server on an empty database `db` with `store.carts` TTL of 10 seconds.
2. Create a document `cart_1` in `store.carts` with `?ttl=3600` and verify the response's `expires` is the write time + 10 seconds.
3. Retrieve `cart_1` with `show_exp=true` and verify `_exp` is the write time + 10 seconds.

## test_expires_param_shorter

Test that an `expires` query parameter earlier than the collection TTL is applied as given.

1. Start Edge Server on an empty database `db` with `store.orders` TTL of 20 seconds.
2. Create a document `order_1` in `store.orders` with `?expires` set to 5 seconds from now and verify the response's `expires` is that time.
3. Retrieve `order_1` with `show_exp=true` and verify `_exp` is that time.

## test_expires_param_capped

Test that an `expires` query parameter later than the collection TTL is capped at the collection TTL.

1. Start Edge Server on an empty database `db` with `store.carts` TTL of 10 seconds.
2. Create a document `cart_1` in `store.carts` with `?expires` set to 1 hour from now and verify the response's `expires` is the write time + 10 seconds.
3. Retrieve `cart_1` with `show_exp=true` and verify `_exp` is the write time + 10 seconds.

## test_exp_capped

Test that `_exp` in the body later than the collection TTL is capped at the collection TTL.

1. Start Edge Server on an empty database `db` with `store.carts` TTL of 10 seconds.
2. Create a document `cart_1` in `store.carts` with `_exp` set to a Unix timestamp 1 hour from now, and verify the response's `expires` is the write time + 10 seconds.
3. Retrieve `cart_1` with `show_exp=true` and verify `_exp` is the write time + 10 seconds.

## test_query_param_beats_exp

Test that a `ttl` or `expires` query parameter overrides `_exp` in the body.

1. Start Edge Server on an empty database `db` with `store.orders` TTL of 20 seconds.
2. Create a document `order_1` in `store.orders` with `?ttl=10` and `_exp: 5` in the body, and verify the response's `expires` is the write time + 10 seconds.
3. Retrieve `order_1` with `show_exp=true` and verify `_exp` is the write time + 10 seconds.
4. Create a document `order_2` in `store.orders` with `?expires` set to 10 seconds from now and `_exp: 5` in the body, and verify the response's `expires` is the `expires` time.
5. Retrieve `order_2` with `show_exp=true` and verify `_exp` is the `expires` time.
