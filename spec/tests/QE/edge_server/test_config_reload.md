# Runtime Config Reload Tests (Edge Server)

This document describes end-to-end tests for reloading the users file and the database config at runtime with
`POST /_config/_reload` (IDEA-2010, CBL-9129, CBL-9378), against real Couchbase Lite clients, Edge Servers and
Sync Gateway. Tests live in `tests/functional/test_config_reload.py` and need Edge Server 1.2 or later.

The Edge Server unit tests already cover the reload endpoint itself: adding, removing and changing users over
REST, 304 for unchanged files, the 422 responses for a removed admin role, a bad password hash, a restart-only
change, an invalid collection config and an invalid `disconnect_on_user_change` value, 401/403 for non-admin
callers, keep-alive and client-cert re-checks, one-time session tokens, raw WebSocket and continuous `_changes`
behavior under `disconnect_on_user_change`, database removal, the response body, the reload audit events and
warnings for unmatched access rules. These tests do not repeat them. They cover what only a real client or a real
deployment shows.

## How Edge Server decides what a reload affects

* A reload can apply changes to `databases` and to the users (`users`, `enable_anonymous_users`,
  `enable_user_access_control`, `disconnect_on_user_change`). A change to `logging`, `https`, `interface`, `cors`,
  `replications`, or the `path`, `password` or `full_sync` of an existing database needs a restart, so the whole
  reload is rejected with 422.
* A declared replication, or a named query's `allow.collections`, that names a collection missing from the config
  makes the config invalid (422). Each database's changes during a reload run in a transaction that is rolled back
  if the reload fails.
* Open syncs: database changes always close the sync, whatever the setting (database no longer shared, sync no
  longer allowed, or any of its collections removed or its sync settings reduced). User changes close the sync only
  when `disconnect_on_user_change` is true (user deleted or password changed, anonymous access disabled, lost sync
  access, or less access to any collection of the database). Both rules look at every collection of the database
  the user can access, not only the collections the client replicates.
* Open changes feeds: a feed always ends if its collection is no longer shared; it ends because of a user change
  only when `disconnect_on_user_change` is true, and only for its own collection.
* Both judge user changes against the users list the connection was authorized with, so every later reload checks
  the connection again.
* A closed connection gets a normal close, not an authentication close code (PRD R2.3 is not met yet), so a client
  reconnects once and is then checked against the new users. `EXPECT_AUTH_CLOSE_CODE` in the test file switches the
  assertions to "no reconnect" once Edge Server sends one.
* Replications Edge Server runs itself are not tied to a user: a reload stops one only if its local database or one
  of its collections is no longer shared.
* A 200 response lists the config changes under `configuration` (`[type, keyspace, item]`) and the user changes
  under `users`.

## Configs and users

`tests/functional/edge_server_config/test_config_reload.json` is the base config:

* Database `travel` with `collections` `travel.hotels`, `travel.airlines` and `travel.landmarks`, client sync, REST
  writes and ad hoc queries on, and the named queries `hotel_ids` (`allow.collections`: `travel.hotels`) and
  `airline_ids` (`allow.collections`: `travel.airlines`). A config that removes `travel.airlines` must also remove
  `airline_ids`.
* Database `names` (default collection), client sync and REST writes on.
* `enable_user_access_control` on, `enable_anonymous_users` off, no `disconnect_on_user_change` key.
* Console logging with the `Listener`, `Server`, `REST`, `Replicate` and `ClientSync` domains at `info`, and an
  audit log of its own for each test (all events).
* Users file `/home/ec2-user/user/config_reload_users.json`.

The tests derive the variants from it: the open config (anonymous access on, access control off for `names`), the
no-sync config (`enable_client_sync: false` for both databases), the mTLS config (an `https` block requiring client
certificates from a CA the test generates) and the SGW config (two continuous, bidirectional replications from Sync
Gateway database `travel`: basic auth into `travel.hotels`, a JWT into `travel.landmarks`).

The tests write the users file themselves, with fresh bcrypt hashes (password `pass` unless stated):

| User | Auth | Roles / access |
|---|---|---|
| the provisioned admin | password | `admin` |
| `admin2` | password | `admin` |
| `alice` | password | `travel.*` and `names.*`: read, write |
| `bob` | password | `travel.*` and `names.*`: read, write (never changed) |
| `carol` | password | `travel.travel.hotels`: read, write; `travel.travel.airlines`: read |
| `dave` | password | `travel.travel.hotels`: read, write |
| `erin`, `frank`, `henry`, `ivy`, `jack` | password | `travel.*`: read, write |
| `airline_rw` | password | `travel.travel.airlines`: read, write |
| `qe-framework` (mTLS tests) | client certificate | `admin` |
| `es-source` (edge-to-edge test) | client certificate | `travel.*`: read, write |

A reload means: write the changed users file and/or config to the Edge Server host, then call
`POST /_config/_reload` as the provisioned admin. Every Couchbase Lite replicator is continuous, push and pull, with
basic auth, unless stated. "Ends with an authentication error" means it stops with `10401` (`-1` on CBL JS, where a
browser cannot see the status of a refused upgrade). Changes feeds are opened with `since=now` and a heartbeat, so
they stay open until Edge Server closes them.

## test_deleted_user_sync_allowed_to_complete

Test that with the default setting, the open replications of a deleted user and of a user whose access was reduced keep syncing with the access they connected with, while every new request, query, session and reconnect is checked against the reloaded users, and a user who is added back can sync again. Restarting Edge Server makes every replicator reconnect on its own (a firewall rule would not: CBL only notices dropped packets at its 5-minute heartbeat).

1. Start Edge Server on the base config, and reset local databases `db1` to `db4` with `travel.hotels`.
2. Mint two one-time sessions for `alice`, start replicators on `travel.hotels` as `alice` (`db1`), as `alice` with the first session (`db2`), as `carol` (`db3`) and as `bob` (`db4`), and wait until all are idle.
3. Write a users file that deletes `alice` and reduces `carol` to read on `travel.travel.hotels`, then send 5 reloads at the same time.
4. Verify exactly one reload returns 200 listing `alice` as removed and `carol` as modified, the others return 304, and the log has the users summary, the cancelled session and a keeps-running entry for each affected sync.
5. Create a doc in each local database and one on Edge Server, and verify every doc reaches both sides, including `carol`'s push to the collection that is now read-only for her.
6. Verify a REST GET as `alice` returns 401, a replicator with `alice`'s unused session is refused, and a REST PUT to `travel.hotels` as `carol` returns 403.
7. Verify as `carol` the named query `hotel_ids` and an ad hoc query on `travel.travel.hotels` return results, and the named query `airline_ids` and an ad hoc query on `travel.travel.airlines` return 403.
8. Restart Edge Server on the same files, so every replicator reconnects on its own.
9. Verify both `alice` replicators stop with 10401, `carol`'s stops with 10403 (pull-only), and `bob`'s returns to idle and syncs a new doc.
10. Start a new replicator as `alice`, and verify it stops with 10401.
11. Reload the original users file, and verify the reload returns 200 listing `alice` as added.
12. Start a new replicator as `alice` on `db1`, and verify it becomes idle and syncs a new doc in both directions.

## test_disconnect_on_user_change

Test that turning on `disconnect_on_user_change` closes every connection of affected users, on every database and for every kind of connection; that a sync counts a reduction to any collection of its database while a changes feed counts only its own collection; that a user deleted by an earlier reload is closed too; that unaffected users stay connected; and that a restart gives the same users.

1. Start Edge Server on the base config, and reset local databases `db1` to `db10` with `travel.hotels` and `travel.airlines`.
2. Mint two one-time sessions for `erin`, then start replicators on `travel.hotels` as `frank` (`db1`), `alice` (`db2`), `erin` (`db3`), `erin` with the first session (`db4`), `carol` (`db5`), `dave` (`db6`), `bob` (`db7`), `ivy` (`db9`) and `jack` (`db10`), and on `names` as `alice` (`db8`).
3. Start changes feeds on `travel.travel.hotels`: `longpoll` (for a doc that is never written) and `sse` as `alice`, and `sse` as `carol` and as `jack`, and wait until all replicators are idle.
4. Reload a users file that deletes `frank` (setting still absent), and verify the reload returns 200 and `frank`'s replicator keeps running and syncs a new doc.
5. Reload a config with `disconnect_on_user_change: true` and a users file that deletes `alice`, changes `erin`'s password, reduces `carol` to read on `travel.travel.hotels`, gives `dave` read and write on `travel.travel.airlines`, reduces `jack` to read on `travel.travel.landmarks` only, and gives `ivy` a new hash of the same password; verify it returns 200 listing `alice` as removed and `carol`, `dave`, `erin`, `ivy` and `jack` as modified.
6. Verify the Edge Server log shows the syncs of `alice` (2), `erin` (2), `carol`, `jack`, `ivy` and `frank` closed within 10 seconds, and none of `bob` or `dave`.
7. Verify both `alice` replicators and both `erin` replicators end with an authentication error.
8. Verify both of `alice`'s feeds end (the `longpoll` response without its closing `last_seq`) and a new changes request as `alice` returns 401.
9. Create a doc in `travel.travel.hotels`, and verify the `carol` and `jack` feeds stay open and deliver it, because both can still read `travel.hotels`.
10. Verify `frank`'s replicator, which kept running after the first reload, ends with an authentication error.
11. Verify `carol`'s replicator ends with 10403 (pull-only), and `jack`'s and `ivy`'s reconnect (their credentials and `travel.hotels` access still work) and sync a new doc.
12. Verify the `bob` and `dave` replicators keep running and sync a new doc, and a new replicator as `dave` on `travel.hotels` and `travel.airlines` pulls `travel.airlines`.
13. Verify the audit log has a `ReplicationDisconnect` event for each closed sync's user, and `ChangesFeedEnded` with reason "user changed by config reload" for both of `alice`'s feeds.
14. Verify a replicator with `erin`'s unused session is refused, one as `erin` with the new password syncs, and one with the old password stops with 10401.
15. Verify a push and pull replicator as `carol` stops with 10403, and a pull replicator as `carol` syncs.
16. Record each user's REST read and write access to `travel.hotels`, `travel.airlines`, `travel.landmarks` and `names`, restart Edge Server on the same files, record it again, and verify both records are identical.

## test_disconnect_during_large_push

Test that a connection closed by a reload in the middle of a large push leaves no partial document or blob on Edge Server, and that the push completes after the client authenticates again. The test fails as inconclusive if the push finished before the reload.

1. Start Edge Server on the base config with `disconnect_on_user_change: true`, and reset local database `db1` with `travel.hotels`.
2. Create 10 docs in `travel.hotels` of `db1`, each with blob `xl2.jpg` or `xl1.jpg`.
3. Start a push replicator as `henry`, and wait until it is busy pushing (inconclusive if it goes idle first).
4. Reload a users file that changes `henry`'s password, and verify the replicator stops with an authentication error.
5. Verify the push was cut short (fewer than 10 docs on Edge Server), and every doc that arrived has its whole blob.
6. Start a push replicator as `henry` with the new password, wait until it is idle, and verify all 10 docs and their blobs are on Edge Server.

## test_auth_settings_changed

Test what happens to open connections when a reload turns off anonymous access, or turns on access control for a database (which counts as reduced user access). Parametrized over the setting: `allow_to_complete` (key absent) and `disconnect` (`disconnect_on_user_change: true`).

1. Start Edge Server on the open config (anonymous access on, access control off for `names`) with the setting under test, and reset local databases `db1` to `db3`.
2. Start replicators on `names` with no credentials (`db1`), as `carol` (`db2`) and as `bob` (`db3`), start an `sse` changes feed on `names` with no credentials, and wait until all replicators are idle.
3. Reload the same config with `enable_anonymous_users: false`, and verify the reload returns 200 with `anonymous_access` "disabled" and the log has "anonymous access disabled".
4. Verify a REST GET on `names` without credentials returns 401, and a new replicator without credentials is refused.
5. Verify the anonymous replicator and feed keep running and deliver a new doc (`allow_to_complete`), or the replicator ends with an authentication error and the feed ends (`disconnect`).
6. Reload a config that also turns on `enable_user_access_control` for `names`.
7. Verify a REST GET on `names` as `carol` (no `names` rule) returns 403, and as `bob` 200.
8. Verify `carol`'s replicator (and the anonymous one) keeps running and syncs (`allow_to_complete`), or Edge Server closes it because she no longer has sync access to `names` and it is refused when it reconnects (`disconnect`).
9. Verify `bob`'s replicator keeps running and syncs a new doc in both directions.

## test_collection_changes_close_connections

Test that removing a collection or reducing a database's sync settings closes every sync to that database, whatever the setting, the user and the collections the client replicates; that changes feeds end only when their own collection goes away; that a rejected reload, REST-only settings, other databases and additions close nothing; and that a collection and its access rules added in the same reload apply together.

1. Start Edge Server on the base config (default setting), and reset local databases `db1` to `db4` with `travel.hotels`, `travel.airlines` and `travel.landmarks`.
2. Start replicators as `bob` on `travel.hotels` (`db1`), `travel.airlines` (`db2`), both (`db3`) and `names` (`db4`), start `sse` feeds as `bob` on `travel.travel.hotels` and `travel.travel.airlines`, and wait until all replicators are idle.
3. Reload a config without `travel.airlines` that still has the named query `airline_ids`, and verify it returns 422 with a reason containing "has no collection", and every replicator and feed stays open.
4. Reload a config without `travel.airlines` and without `airline_ids`, and verify it returns 200 and `configuration` lists `["removed", "/travel.travel.airlines"]` and the removed query.
5. Verify Edge Server closes the `db1`, `db2` and `db3` syncs, including `db1`, which never replicated `travel.airlines`; `db2` and `db3` stop with an error that is not an authentication error when they reconnect, `db1` reconnects and syncs, and the `names` replicator keeps running.
6. Verify the `travel.travel.airlines` feed ends with audit reason "collection/database removed", and the `travel.travel.hotels` feed stays open and delivers a new doc.
7. Start a new replicator as `bob` on `travel.airlines`, and verify it stops with an error, while the `db1` replicator stays idle.
8. Reload the base config (`travel.airlines` and `airline_ids` back) with a users file that gives `carol` read on `travel.travel.landmarks`, and verify it returns 200 and closes no sync.
9. Verify a pull replicator as `carol` on `travel.landmarks` pulls a new landmark, and a replicator as `airline_rw` syncs `travel.airlines` again under its unchanged rule.
10. Reload a config with `enable_client_writes: false` for `travel`, and verify it returns 200, every open replicator keeps running and pushes a new doc, and a REST PUT to `travel.travel.hotels` as `bob` returns 403.
11. Reload a config with `enable_client_sync: "pull"` for `travel`, verify Edge Server closes every open sync on `travel` and the `names` replicator keeps running, then start a new pull replicator and a new push replicator on `travel.hotels` and record which one syncs.
12. Reload a config with `enable_client_sync: false` for `travel`, and verify the replicator that synced in the previous step stops, a new replicator on `travel` is refused with 10403, a REST GET on `travel` as `bob` returns 200, and the `travel.travel.hotels` feed has stayed open.
13. Verify the Edge Server log gives the reason for each closed sync, and that `enable_client_sync: "pull"` lets clients pull, not push, as the documentation says.

## test_sync_enabled_by_reload

Test that a reload can turn on sync for a database when no database allowed sync at startup.

1. Start Edge Server on the no-sync config (`enable_client_sync: false` for both databases), and reset local database `db1` with `travel.hotels`.
2. Start a replicator as `bob` on `travel.hotels`, and verify it is refused.
3. Reload a config with `enable_client_sync: true` for `travel`, and verify it returns 200.
4. Start a replicator as `bob` on `travel.hotels`, and verify it becomes idle and syncs a new doc in both directions.

## test_invalid_reload_changes_nothing

Test that a reload that Edge Server rejects returns 422, applies nothing from either file, leaves nothing behind in the databases and drops no connection, even with `disconnect_on_user_change` on. Parametrized over the invalid input:

| Case | Invalid input | Reason starts with |
|---|---|---|
| `missing_users_file` | the config points `users` at a file that does not exist | `Invalid config:` |
| `malformed_users_json` | truncated JSON in the users file | `Invalid config:` |
| `empty_users_file` | a users file holding only a space (the sidecar cannot write a 0-byte file) | `Invalid config:` |
| `unknown_role` | `alice` has role `superuser` | `Invalid config:` |
| `invalid_access` | `alice` has `travel.*`: `delete` | `Invalid config:` |
| `access_not_a_list` | `alice` has `travel.*`: `"read"` (a string, not a list) | `Invalid config:` |
| `plaintext_password` | `alice`'s password is plaintext | `Invalid config:` |
| `admin_without_password` | the provisioned admin and `admin2` have no password | `Invalid config: the users list must include an admin with a password` |
| `malformed_config_json` | truncated JSON in the config file | `New config is unreadable:` |
| `misspelled_setting` | config has `disconnect_on_user_changes: true` | `Invalid config:` |
| `query_unknown_collection` | config adds a named query with `allow.collections`: `travel.nosuch` | `Invalid config:` (and "has no collection") |
| `rolled_back_collection` | config sets `create: true` on `travel` and adds `travel.newcoll` with an invalid `indexes` (`5`), so the collection is created and then the reload fails | `Invalid config:` |
| `restart_needed` | config sets `full_sync: true` on `travel`; users file adds `gina` (PRD R1.12) | `Restart needed` (and "full_sync") |

Users-file cases also write a config that removes `travel.landmarks`; config cases also write a users file that deletes `alice`. Neither change may be applied. (A malformed keyspace such as `travel..hotels` is not a case: Edge Server accepts it as a rule that never matches.)

1. Start Edge Server on the base config with `disconnect_on_user_change: true`, reset local database `db1` with `travel.hotels`, start a replicator as `alice`, and wait until it is idle.
2. Write the invalid input for the case, with a valid change to the other file (a config without `travel.landmarks`, or a users file without `alice`).
3. Reload, and verify it returns 422 with a reason that starts with the case's prefix, and the audit log has a `ReloadConfigFailed` event.
4. Verify `alice`'s replicator keeps running and syncs a new doc, a REST GET as `alice` returns 200, `travel.travel.landmarks` still exists, and (for `restart_needed`) `gina` was not added.
5. For `rolled_back_collection`, reload a config that lists `travel.newcoll` without `create`, and verify it returns 422 "No such collection": the rejected reload did not leave the collection behind.
6. Restore the original users file and config, reload, and verify it returns 304.

## test_reload_over_mtls

Test reloading on an Edge Server that requires client certificates: an admin must authenticate with a password (CBL-8479), and a users file whose only admin has no password is rejected.

1. Start Edge Server on the mTLS config, where the framework's client certificate is the certificate-only admin `qe-framework`.
2. Write a users file that adds `gina`, reload with only the client certificate, and verify it returns 401, `gina` is not added, and the audit log has `PublicUserAuthFailed` for `qe-framework` over TLS.
3. Reload with the client certificate and the admin's password, and verify it returns 200 listing `gina` as added, and a REST GET as `gina` over TLS returns 200.
4. Write a users file in which `qe-framework` is the only admin, reload with the certificate and the admin's password, and verify it returns 422 "the users list must include an admin with a password".
5. Restore the users file with `gina`, reload, and verify it returns 304 and `gina` still has access.

## test_server_replications_survive_reload

Test that the replications Edge Server runs itself (declared in the config, or started with `_replicate`) are not restarted or stopped by a reload that does not change them, including when the admin who started one is deleted; that one stops when its collection is removed; and that a reload which changes a declared replication, or removes a collection it uses, is rejected. Parametrized over the setting: `allow_to_complete` and `disconnect`. (`_replicate` reports no start time, so the task ID stands for "not restarted".)

1. Set up Sync Gateway database `travel` (hotels, airlines, landmarks) with a basic-auth user and a JWT provider, and seed a doc in each collection.
2. Start Edge Server on the SGW config (a basic-auth replication into `travel.hotels` and a JWT replication into `travel.landmarks`) with the setting under test, and wait until both are idle.
3. As `admin2`, start a continuous bidirectional `_replicate` from Sync Gateway into `travel.airlines`.
4. Record the task IDs of all three replications from `GET /_replicate`.
5. Reload a users file that deletes `admin2` and `alice` (config unchanged), and verify it returns 200.
6. Verify all three replications keep their task IDs, are idle, and replicate a new doc from Sync Gateway to Edge Server and one from Edge Server to Sync Gateway.
7. Reload a config that adds a named query to `travel` and leaves `replications` unchanged.
8. Verify all three replications keep their task IDs and replicate a new doc in both directions.
9. Reload a config that changes only the JWT replication's `openid_token`, and verify it returns 422 "Restart needed" naming the `replications` setting, and the task IDs are unchanged.
10. Reload a config without `travel.hotels` (and `hotel_ids`), and verify it returns 422 naming the configured replication, and the task IDs are unchanged.
11. Reload a config without `travel.airlines` and `airline_ids`, and verify it returns 200, the `_replicate` stops (log "keyspace travel.travel.airlines no longer shared"), and both configured replications keep their task IDs and replicate a new doc.

## test_cert_user_removed_closes_edge_to_edge_sync

Test that deleting a user who signs in with a client certificate closes their sync, as seen by another Edge Server replicating with that certificate. Until Edge Server sends an authentication close code, Edge Server 2 reconnects exactly once, gets 403 and stops. It can sync again once the user is added back. Also checks that a reload applies only to the Edge Server that receives it.

1. Generate a CA, a server certificate for Edge Server 1, and a client certificate with CN `es-source` for Edge Server 2.
2. Start Edge Server 1 on the mTLS config with `disconnect_on_user_change: true`, and Edge Server 2 on the base config.
3. On Edge Server 2, start a continuous replication pulling `travel.hotels` from Edge Server 1 with the `es-source` certificate, wait until it is idle, and verify a new doc comes through.
4. On Edge Server 1, reload a users file that deletes `es-source` and `alice`.
5. Verify Edge Server 1 logs the `es-source` sync closed because the user was deleted, with a `ReplicationDisconnect` audit event for `es-source`.
6. Verify Edge Server 2's replication stops with 403 after exactly one reconnect attempt (no reconnect once Edge Server sends an authentication close code).
7. Restart the replication on Edge Server 2, and verify it is refused with 403 "Client certificate not authorized".
8. Verify a REST GET as `alice` returns 401 on Edge Server 1 and 200 on Edge Server 2.
9. Reload Edge Server 1 with `es-source` added back, and verify a new replication on Edge Server 2 becomes idle and pulls a new doc.
