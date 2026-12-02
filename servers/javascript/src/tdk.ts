//
// test/tdk.ts
//
// Copyright 2025-Present Couchbase, Inc.
//
// Use of this software is governed by the Business Source License included
// in the file licenses/BSL-Couchbase.txt.  As of the Change Date specified
// in that file, in accordance with the Business Source License, use of this
// software will be governed by the Apache License, Version 2.0, included in
// the file licenses/APL2.txt.
//

/* eslint-disable @typescript-eslint/require-await */

import { KeyPathCache } from "./keyPath";
import { LogSlurpSender } from "./logSlurpSender";
import { browserInfo, check, docToJSON, errorInfo, HTTPError, normalizeCollectionID, statusLine } from "./utils";
import { Snapshot } from "./snapshot";
import type { TestRequest } from "./testServer";
import * as tdk from "./tdkSchema";
import * as cbl from "@couchbase/lite-js";
import * as logtape from "@logtape/logtape";
import { TDKConflictResolvers } from "./conflictResolvers";
import { CreateFilter } from "./filters";

interface ReplicatorInfo {
    replicator: cbl.Replicator;
    documents?: tdk.DocumentReplication[];
    finished: boolean;
    error?: Error;
}

/** Parameter type of Collection.updateMultiple.
 *  TODO: Replace with `cbl.MultipleUpdates` once that's exported from CBL. */
interface CollectionUpdates {
    save?: cbl.CBLDocument[];
    delete?: cbl.CBLDocument[];
    bestEffort?: boolean;
    onConflict?: cbl.ConflictHandler;
}

/** Statuses worth another attempt: server errors, plus the two "come back later" codes.
 *
 *  403 is deliberately absent.  GitHub uses it for some secondary rate limits, but it is
 *  also the ordinary answer for a file you may not read, and retrying that would triple
 *  the cost of every genuine permission error.
 */
function isRetryableStatus(status: number): boolean {
    return status >= 500 || status === 408 || status === 429;
}

/** How long one request may keep retrying its dataset/blob fetches; the client waits 120s for a WebSocket reply. */
const kFetchDeadlineMs = 100_000;
/** Per-attempt fetch timeout, generous enough for the largest (50 MB) blob. */
const kFetchTimeoutMs = 60_000;
/** First delay between fetch attempts; doubles after each attempt, up to kFetchMaxBackoffMs. */
const kFetchRetryDelayMs = 1_000;
const kFetchMaxBackoffMs = 30_000;

export const APIVersion = 1;

/** Implementation of the TDK API, as a delegate object for TestServer. */
export class TDKImpl implements tdk.TDK, AsyncDisposable {
    async [Symbol.asyncDispose]() {
        await this.#closeDatabases();
        this.#logSender?.close();
        this.#logSender = undefined;
    }

    async #closeDatabases() {
        for (const [id, repl] of this.#replicators) {
            if (!repl.finished) {
                this.#logger.info`Reset: Stopping replicator ${id}`;
                repl.replicator.stop();
            }
        }
        this.#replicators.clear();

        for (const db of this.#databases.values()) {
            this.#logger.info`Reset: Closing database ${db.name}`;
            await db.closeAndDelete();
        }
        this.#databases.clear();
    }

    //////// NEW SESSION
    async [tdk.NewSessionCommand](rq: tdk.NewSessionRequest): Promise<void> {
        check(this.#sessionID === undefined, "Can't start a second session");
        this.#sessionID = rq.id;
        if (rq.logging) {
            this.#logger.info`Connecting to LogSlurp at ${rq.logging.url} with id=${rq.id}, tag=${rq.logging.tag}`;
            this.#logSender = new LogSlurpSender(rq.logging.url, rq.id, rq.logging.tag);
            await this.#logSender.waitForConnected(5000);
        }
    }

    //////// GET INFO
    async [tdk.GetInfoCommand](_rq: TestRequest): Promise<tdk.GetInfoResponse> {
        return {
            version: cbl.Version,
            apiVersion: APIVersion,
            cbl: "couchbase-lite-js",
            device: {
                ...browserInfo(navigator.userAgent),
                "User-Agent": navigator.userAgent,
            },
        };
    }

    //////// RESET
    async [tdk.ResetCommand](rq: tdk.ResetRequest): Promise<void> {
        await this.#closeDatabases();
        const deadline = Date.now() + kFetchDeadlineMs;
        if (rq.databases) {
            for (const name of Object.getOwnPropertyNames(rq.databases)) {
                const what = rq.databases[name];
                if ("dataset" in what) await this.#loadDataset(name, what.dataset, deadline);
                else await this.#createDatabase(name, what.collections);
            }
        }
        if (rq.test) {
            this.#logger.info(`>>>>>>>>>> ${rq.test}`);
        }
    }

    //////// GET ALL DOCUMENTS
    async [tdk.GetAllDocumentsCommand](rq: tdk.GetAllDocumentsRequest): Promise<tdk.GetAllDocumentsResponse> {
        const db = this.#getDatabase(rq.database);
        const response: tdk.GetAllDocumentsResponse = {};
        for (const inputColl of rq.collections) {
            const collName = normalizeCollectionID(inputColl);
            if (collName in db.collections) {
                const coll = db.getCollection(collName);
                const docs = new Array<{ id: cbl.DocID; rev: cbl.RevID }>();
                response[inputColl] = docs;
                await coll.eachDocument((doc) => {
                    const m = cbl.meta(doc);
                    docs.push({ id: m.id, rev: m.revisionID! });
                    return true;
                });
            }
        }
        return response;
    }

    //////// GET DOCUMENT
    async [tdk.GetDocumentCommand](rq: tdk.GetDocumentRequest): Promise<tdk.GetDocumentResponse> {
        const coll = this.#getDatabase(rq.database).getCollection(normalizeCollectionID(rq.document.collection));
        const doc = await coll.getDocument(rq.document.id);
        if (!doc) throw new HTTPError(404, `Document '${rq.document.collection}.${rq.document.id}' not found`);
        const m = cbl.meta(doc);
        const jsonBody = docToJSON(doc);
        return { _id: rq.document.id, _revs: m.revisionID!, ...jsonBody };
    }

    //////// UPDATE DATABASE:
    async [tdk.UpdateDatabaseCommand](rq: tdk.UpdateDatabaseRequest): Promise<void> {
        const db = this.#getDatabase(rq.database);
        const dbUpdates = new Map<cbl.Collection, CollectionUpdates>();
        const deadline = Date.now() + kFetchDeadlineMs;

        // Wrapping this loop in a transaction won't work, because the async call to downloadBlob
        // is illegal: the only async calls you can make in a transaction are calls to that DB.
        // Instead, we collect the docs to update/delete and then do a batch update at the end.
        for (const update of rq.updates) {
            const coll = db.getCollection(normalizeCollectionID(update.collection));
            let collUpdates = dbUpdates.get(coll);
            if (!collUpdates) {
                collUpdates = { save: [], delete: [] };
                dbUpdates.set(coll, collUpdates);
            }

            const doc = (await coll.getDocument(update.documentID)) ?? coll.createDocument(update.documentID);

            function updatePath(pathStr: string, value: cbl.CBLValue | undefined): void {
                if (!KeyPathCache.path(pathStr).write(doc, value))
                    throw new HTTPError(400, `Invalid path ${pathStr} in doc ${update.documentID}`);
            }

            switch (update.type) {
                case "UPDATE": {
                    if (update.updatedProperties) {
                        for (const props of update.updatedProperties) {
                            for (const pathStr of Object.getOwnPropertyNames(props))
                                updatePath(pathStr, props[pathStr]);
                        }
                    }
                    if (update.removedProperties) {
                        for (const props of update.removedProperties) {
                            updatePath(props, undefined);
                        }
                    }
                    if (update.updatedBlobs) {
                        for (const pathStr of Object.getOwnPropertyNames(update.updatedBlobs)) {
                            const blob = await this.#downloadBlob(update.updatedBlobs[pathStr], deadline);
                            updatePath(pathStr, blob);
                        }
                    }
                    collUpdates.save!.push(doc);
                    break;
                }
                case "DELETE":
                    collUpdates.delete!.push(doc);
                    break;
                case "PURGE":
                    await coll.purge(doc); // Collection.updateMultiple doesn't do purges
                    break;
            }
        }

        // Now update the database:
        for (const collection of dbUpdates.keys()) await collection.updateMultiple(dbUpdates.get(collection)!);
    }

    //////// START REPLICATOR:
    async [tdk.StartReplicatorCommand](rq: tdk.StartReplicatorRequest): Promise<tdk.StartReplicatorResponse> {
        const db = this.#getDatabase(rq.config.database);
        const config: cbl.ReplicatorConfig = {
            database: db,
            url: rq.config.endpoint,
            collections: {},
        };
        if (rq.config.authenticator) config.credentials = credentialsFromAuthenticator(rq.config.authenticator);
        for (const colls of rq.config.collections) {
            const collCfg: cbl.ReplicatorCollectionConfig = {};
            if (rq.config.replicatorType !== "pull") {
                collCfg.push = {
                    continuous: rq.config.continuous,
                    filter: CreateFilter(colls.pushFilter),
                };
            }

            if (rq.config.replicatorType !== "push") {
                collCfg.pull = {
                    continuous: rq.config.continuous,
                    enableAutoPurge: rq.config.enableAutoPurge,
                    channels: colls.channels,
                    filter: CreateFilter(colls.pullFilter),
                };
                if (colls.conflictResolver) {
                    const name = colls.conflictResolver.name;
                    const resolverFn = TDKConflictResolvers[name]?.(colls.conflictResolver);
                    check(resolverFn !== undefined, `Unknown conflict resolver "${name}"`);
                    collCfg.pull.conflictResolver = resolverFn;
                }
            }

            if (colls.documentIDs) collCfg.documentIDs = colls.documentIDs;

            if (rq.reset) collCfg.resetCheckpoint = rq.reset;

            for (const collName of colls.names) config.collections[normalizeCollectionID(collName)] = collCfg;
        }

        const repl = new cbl.Replicator(config);
        const info: ReplicatorInfo = { replicator: repl, documents: [], finished: false };

        if (rq.config.enableDocumentListener) {
            repl.onDocuments = (collection, direction, documents) => {
                if (info.documents === undefined) info.documents = [];
                for (const doc of documents) {
                    const flags: ("deleted" | "accessRemoved")[] = [];
                    doc.deleted && flags.push("deleted");
                    doc.lostAccess && flags.push("accessRemoved");

                    info.documents.push({
                        collection: collectionIDWithScope(collection.name),
                        documentID: doc.docID,
                        isPush: direction === "push",
                        flags: flags,
                        error: errorInfo(doc.error),
                    });
                }
            };
        }

        const id = `repl-${++this.#idCounter}`;
        this.#replicators.set(id, info);
        repl.run().then(
            (_ok) => {
                info.finished = true;
            },
            (error) => {
                info.finished = true;
                info.error = error as Error;
            },
        );
        return { id };
    }

    //////// STOP REPLICATOR:
    async [tdk.StopReplicatorCommand](rq: tdk.StopReplicatorRequest): Promise<void> {
        const info = this.#replicators.get(rq.id);
        if (!info) throw new HTTPError(400, `No replicator with ID "${rq.id}"`);
        info.replicator.stop();
    }

    //////// REPLICATOR STATUS:
    async [tdk.GetReplicatorStatusCommand](
        rq: tdk.GetReplicatorStatusRequest,
    ): Promise<tdk.GetReplicatorStatusResponse> {
        const info = this.#replicators.get(rq.id);
        if (!info) throw new HTTPError(400, `No replicator with ID "${rq.id}"`);
        const status = info.replicator.status;
        const documents = info.documents;
        info.documents = undefined;

        return {
            activity: status.status?.toUpperCase() ?? "CONNECTING",
            progress: { completed: status.status === "stopped" },
            documents: documents,
            error: errorInfo(info.error ?? status.error),
        };
    }

    //////// RUN QUERY:
    async [tdk.RunQueryCommand](rq: tdk.RunQueryRequest): Promise<tdk.RunQueryResponse> {
        const db = this.#getDatabase(rq.database);
        const rows = await db.createQuery(rq.query).execute();
        return {
            results: rows,
        };
    }

    //////// LOG:
    async [tdk.LogCommand](rq: tdk.LogRequest): Promise<void> {
        this.#logger.info(rq.message);
    }

    //////// PERFORM MAINTENANCE:
    async [tdk.PerformMaintenanceCommand](rq: tdk.PerformMaintenanceRequest): Promise<void> {
        const db = this.#getDatabase(rq.database);
        switch (rq.maintenanceType) {
            case "compact":
                await db.performMaintenance("compact");
                break;
            default:
                throw new HTTPError(501, "Unimplemented maintenance type");
        }
    }

    //////// SNAPSHOT DOCUMENTS:
    async [tdk.SnapshotDocumentsCommand](rq: tdk.SnapshotDocumentsRequest): Promise<tdk.SnapshotDocumentsResponse> {
        const db = this.#getDatabase(rq.database);
        const snap = new Snapshot(db);
        for (const d of rq.documents) await snap.record(d.collection, d.id);
        const snapID = crypto.randomUUID();
        this.#snapshots.set(snapID, snap);
        return { id: snapID };
    }

    //////// VERIFY DOCUMENTS:
    async [tdk.VerifyDocumentsCommand](rq: tdk.VerifyDocumentsRequest): Promise<tdk.VerifyDocumentsResponse> {
        const db = this.#getDatabase(rq.database);
        const snap = this.#snapshots.get(rq.snapshot);
        if (snap === undefined) throw new HTTPError(400, `No such snapshot ${rq.snapshot}`);
        if (snap.db !== db) throw new HTTPError(400, `Snapshot is of a different database, ${db.name}`);
        const deadline = Date.now() + kFetchDeadlineMs;
        return await snap.verify(rq.changes, async (url) => this.#downloadBlob(url, deadline));
    }

    //-------- Internals:

    #getDatabase(name: string): cbl.Database {
        const db = this.#databases.get(name);
        if (!db) throw new HTTPError(400, `No open database "${name}"`);
        return db;
    }

    async #createDatabase(name: string, collections: readonly string[] | undefined): Promise<cbl.Database> {
        check(!this.#databases.has(name), `There is already an open database named ${name}`);
        let colls: Record<string, cbl.CollectionConfig> = {};
        if (collections) {
            for (const coll of collections) colls[normalizeCollectionID(coll)] = {};
        }
        this.#logger.info`Reset: Creating database ${name} with ${collections?.length ?? 0} collection(s)`;
        const db = await cbl.Database.open({ name: name, version: 1, collections: colls });
        if (import.meta.env.VITE_ENCRYPTED_DBS === "true") {
            this.#logger.info`- VITE_ENCRYPTED_DBS set, adding encryption to ${name}`;
            await db.changeEncryptionKey("password");
        }

        this.#databases.set(name, db);
        return db;
    }

    async #loadDataset(dbName: string, datasetName: string, deadline: number) {
        const url = tdk.kDatasetBaseURL + datasetName + "/";

        const fetchRelative = async (suffix: string): Promise<string> =>
            this.#fetchWithRetry(url + suffix, deadline, async (response) => {
                if (response.status !== 200)
                    throw new HTTPError(502, `Unable to load dataset <${url + suffix}>: ${statusLine(response)}`);
                return await response.text();
            });

        this.#logger.info`Loading database ${dbName} from dataset ${datasetName} at ${url} ...`;
        const config = JSON.parse(await fetchRelative("index.json")) as tdk.DatasetIndex;
        if (typeof config.name !== "string" || !Array.isArray(config.collections))
            throw new HTTPError(400, `Not a valid dataset index at <${url}index.json>`);

        const db = await this.#createDatabase(dbName, config.collections);

        let totalDocs = 0,
            totalBlobs = 0;
        for (const collID of config.collections) {
            this.#logger.debug`- Loading docs in collection ${collID}...`;
            const collection = db.getCollection(normalizeCollectionID(collID));
            const docs: cbl.CBLDocument[] = [];
            const jsonl = await fetchRelative(`${collID}.jsonl`);
            for (const line of jsonl.trim().split("\n")) {
                if (line.trim().length > 0) {
                    const doc = JSON.parse(line) as tdk.DatasetDoc;
                    const id = cbl.DocID(doc._id);
                    const body: cbl.JSONObject = doc;
                    delete body["_id"];

                    // Search for blobs and download the data:
                    totalBlobs += await this.#installBlobs(body, url, deadline);

                    docs.push(collection.createDocument(id, body));
                }
            }
            await collection.updateMultiple({ save: docs });
            this.#logger.info`- Added ${docs.length} docs to collection ${collID}...`;
            totalDocs += docs.length;
        }
        this.#logger.info`Finished creating database ${dbName} with ${totalDocs} docs and ${totalBlobs} blobs.`;
    }

    async #installBlobs(doc: cbl.JSONObject, datasetURL: string, deadline: number): Promise<number> {
        let totalBlobs = 0;
        const _installBlobs = async (obj: cbl.CBLValue): Promise<cbl.NewBlob | undefined> => {
            if (Array.isArray(obj)) {
                let i = 0;
                for (const v of obj) {
                    const blob = await _installBlobs(v); // recurse
                    if (blob) obj[i] = blob;
                    ++i;
                }
            } else if (typeof obj === "object" && obj !== null) {
                obj = obj as cbl.CBLDictionary;
                if (obj["@type"] === "blob" && typeof obj.digest === "string") {
                    ++totalBlobs;
                    return await this.#downloadDataSetBlob(obj as unknown as cbl.Bloblike, datasetURL, deadline);
                }
                for (const key of Object.getOwnPropertyNames(obj)) {
                    const blob = await _installBlobs(obj[key]); // recurse
                    if (blob) obj[key] = blob;
                }
            }
            return undefined;
        };
        await _installBlobs(doc);
        return totalBlobs;
    }

    async #downloadDataSetBlob(blobMeta: cbl.Bloblike, datasetURL: string, deadline: number): Promise<cbl.NewBlob> {
        check(blobMeta.digest.startsWith("sha1-"), "Unexpected prefix in blob digest");
        const digest = blobMeta.digest.substring(5).replaceAll("/", "_");
        const blobURL = `${datasetURL}Attachments/${digest}.blob`;
        this.#logger.info`  - downloading blob ${blobMeta.digest}`;
        const contents = await this.#downloadBlobContents(blobURL, deadline);
        return new cbl.NewBlob(contents, blobMeta.content_type);
    }

    async #downloadBlob(blobURL: string, deadline: number): Promise<cbl.NewBlob> {
        if (blobURL.endsWith(".zip")) throw new HTTPError(501, "Unzipping blobs is not supported");
        const contents = await this.#downloadBlobContents(blobURL, deadline);
        const type = blobURL.endsWith(".jpg") ? "image/jpeg" : "application/octet-stream";
        return new cbl.NewBlob(contents, type);
    }

    /** Fetches `url` and reads its body via `consume`, retrying transient failures.
     *
     *  Dataset and blob fixtures are fetched over the network, so a single dropped
     *  connection or 5xx would otherwise fail the test outright.  `consume` runs inside
     *  the retry so that a connection lost partway through the body is retried too, and
     *  so the per-attempt timeout covers the whole transfer rather than just the headers.
     *  A response the caller considers final -- a 404, say -- is signalled by throwing
     *  HTTPError from `consume`, which is passed straight through: retrying a
     *  deterministic answer only wastes time.
     */
    async #fetchWithRetry<T>(
        url: string | URL,
        deadline: number,
        consume: (response: Response) => Promise<T>,
    ): Promise<T> {
        let backoff = kFetchRetryDelayMs;
        for (let attempt = 1; ; attempt++) {
            let lastError: unknown;
            try {
                const timeout = Math.max(1, Math.min(kFetchTimeoutMs, deadline - Date.now()));
                const response = await fetch(url, { signal: AbortSignal.timeout(timeout) });
                if (!isRetryableStatus(response.status)) return await consume(response);
                const body = (await response.text().catch(() => "")).slice(0, 200);
                lastError = `${statusLine(response)}${body ? ` (response body: ${body})` : ""}`;
            } catch (error) {
                if (error instanceof HTTPError)
                    throw new HTTPError(error.code, `${error.message} (attempt ${attempt})`);
                lastError = error;
            }

            const wait = backoff * (0.8 + Math.random() * 0.4);
            if (Date.now() + wait > deadline) {
                throw new HTTPError(
                    502,
                    `Unable to fetch <${String(url)}> : ${String(lastError)} (attempt ${attempt})`,
                );
            }
            this.#logger
                .warn`Fetch of ${String(url)} failed (attempt ${attempt}): ${String(lastError)}; retrying in ${Math.round(wait)}ms`;
            await new Promise((resolve) => setTimeout(resolve, wait));
            backoff = Math.min(backoff * 2, kFetchMaxBackoffMs);
        }
    }

    async #downloadBlobContents(blobURL: string, deadline: number): Promise<Uint8Array> {
        // kBlobBaseURL may be relative (local fixtures), which new URL() rejects as a base.
        const absURL = new URL(blobURL, new URL(tdk.kBlobBaseURL, location.href));
        return this.#fetchWithRetry(absURL, deadline, async (response) => {
            if (response.status !== 200) {
                let status = 502;
                if (response.status === 404) {
                    status = 400;
                }

                throw new HTTPError(status, `Unable to load blob from <${absURL}>: ${statusLine(response)}`);
            }
            const data = await response.arrayBuffer();
            return new Uint8Array(data);
        });
    }

    readonly #databases = new Map<string, cbl.Database>();
    readonly #replicators = new Map<string, ReplicatorInfo>();
    readonly #snapshots = new Map<string, Snapshot>();
    readonly #logger = logtape.getLogger("TDK");
    #idCounter = 0;
    #sessionID?: string;
    #logSender?: LogSlurpSender;
}

/** Adds the default scope name, if necessary, to an outgoing collection ID. */
function collectionIDWithScope(id: string): string {
    return id.includes(".") ? id : `_default.${id}`;
}

type ReplicatorCredentials = NonNullable<cbl.ReplicatorConfig["credentials"]>;
/** Maps a TDK authenticator onto the SDK's credentials type.
 *
 *  | `BASIC`   | `{username, password}`       | Standard user and password auth |
 *  | `BEARER`  | `{type: Bearer, token}`      | JWT authentication |
 *  | `SESSION` | `{type: Session, sessionID}` | Pass an explicit sessionID from outside cbl-js |
 *  | absent    | `undefined`                  | Anonymous / GUEST or Cookie based auth |
 */
function credentialsFromAuthenticator(auth: tdk.ReplicatorAuthenticator): ReplicatorCredentials {
    switch (auth.type) {
        case "BASIC": {
            const basic = auth as tdk.ReplicatorBasicAuthenticator;
            check(
                typeof basic.username === "string" && typeof basic.password === "string",
                "BASIC authenticator requires username and password",
            );
            return { username: basic.username, password: basic.password };
        }
        case "BEARER": {
            const bearer = auth as tdk.ReplicatorBearerAuthenticator;
            check(
                typeof bearer.token === "string" && bearer.token.length > 0,
                "BEARER authenticator requires a non-empty token",
            );
            return { type: cbl.CredentialType.Bearer, token: bearer.token };
        }
        case "SESSION": {
            const session = auth as tdk.ReplicatorSessionAuthenticator;
            check(
                typeof session.sessionID === "string" && session.sessionID.length > 0,
                "SESSION authenticator requires a non-empty 'sessionID'",
            );
            return { type: cbl.CredentialType.Session, sessionID: session.sessionID };
        }
        default:
            throw new HTTPError(501, `Unsupported authenticator type "${(auth as { type: string }).type}"`);
    }
}
