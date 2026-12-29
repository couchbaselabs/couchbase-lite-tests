# Database Config Concurrency Tests

These tests look for a Sync Gateway node that hangs while every node updates, deletes and recreates one database at
the same time. Each node gets one writer, so every node always has a config change in flight. The order of the
requests is random, so a failure is investigated from the Sync Gateway logs.

A recreate or delete that takes longer than 30 seconds fails the test. Other requests fail it after the framework's
default timeout of 300 seconds, because upserts can retry for long while CBG-5931 is open. A write must succeed or
return an allowed error. A read must succeed, or answer that the database is deleted. The test fails at the first
request that breaks these rules.

A node answers that the database is deleted when its config is gone from the bucket. With admin API authentication
on, as on AWS, the answer is 403. With it off, as on Rosmar, it is 404 "no such database".

## test_concurrent_db_config_operations

Writers pick these operations at random:

| Operation | Request | Allowed errors |
|---|---|---|
| upsert config | `POST /posts/_config` | deleted (403 or 404), 404 "missing" when another node deletes the config first |
| recreate database | `PUT /posts/` | 412 "Duplicate database name" when the database already exists |
| delete database | `DELETE /posts/` | deleted (403 or 404), 404 "no such database" when another node deletes the database first, 500 "bucket name cannot be empty" in its place before 4.2.0 (CBG-6190) |

Upserts and recreates send the config that the database started with.

1. Configure the `posts` dataset on the Sync Gateway cluster
2. Read the config of the database, to send with the upsert config and recreate database operations
3. On every node, start a writer that sends 15 random operations, one after another
4. Until the writers finish, read the database status and the database list from every node, round after round.
   Every request must succeed or return an error its operation allows
