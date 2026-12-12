# Local-first project synchronization

Interpres can synchronize append-only editorial project state through one
Automerge document per project. Synchronization is optional. With `sync.enabled:
false` (or no `sync` section), the existing project layout and review workflow
are unchanged.

## State boundary

The current vertical slice classifies state as follows:

| Class | Current handling |
| --- | --- |
| Editorial revisions, annotations, issue resolutions, causal parents, revision heads | Stored as immutable records in the project Automerge document and materialized as the existing append-only JSON files |
| Project identity and Automerge schema metadata | Stored in the Automerge document |
| Reviewer continuation | Derived from synchronized revision heads and approval state; browser URL/local storage is only a navigation hint |
| Review-ready canonical chunks and their active machine-stage lineage | Packed as immutable, content-addressed review bundles; Automerge carries only their digests and the private sync server transfers missing blobs |
| Superseded attempts, unrelated cache entries, retrieval indexes, challenge results, and incomplete runs | Remain machine-local and are not copied |
| Source corpora and source code | Not synchronized by Automerge. Source code remains Git-managed; corpus placement remains project setup |
| Model weights, `.venv`, `.cache` runtime scratch, `__pycache__`, sockets/locks, secrets, provider settings | Machine-local and never synchronized |

The Automerge document deliberately uses a registry keyed by both revision ID
and canonical content digest. That makes concurrent additions commute while
also preserving enough information to reject the same revision ID with
different content as an integrity error.

Large immutable pipeline artifacts are not embedded in the document. When a
chunk reaches a complete final draft, Interpres packages its canonical chunk
record and only the active dependency lineage selected by the reviewer. The
bundle is named by its SHA-256 digest, advertised through Automerge, and copied
through the server's `/blobs/<digest>` endpoint. The receiving device verifies
the digest before materializing the normal `chunks.jsonl` and stage-cache files,
so the existing reviewer does not need a separate artifact-reading path.
`run`, `resume`, `resume-failed`, and `refinalize` publish newly completed
bundles at the end of the command. Reviewer operations also retry the exchange,
which lets an offline generating device catch up after connectivity returns.

## Editorial causality

New revisions contain `parent_revision_ids`. Older records with only
`base_revision_id` are read as a single-parent revision, so no migration is
required.

- No heads means no editorial revision.
- One head is the current revision.
- Multiple heads are an explicit concurrent-edit conflict. No translation text
  is selected or CRDT-merged.
- A human reconciliation revision names every current head as its parents.

Timestamps and revision numbers remain useful audit/display metadata but do not
choose a winner. Revision IDs are UUID-based and globally unique.

## Install the local Automerge runtime

Sync-disabled installations need no Node dependency. On each device that will
enable sync, install Node.js 22.13 or newer and install the pinned runtime:

```text
npm install --prefix interpres/sync_runtime
```

Each device gets durable local Automerge storage under
`.interpres/automerge` by default. This directory is intentionally ignored by
Git and must not be shared by a filesystem synchronization tool.

## Configuration

Add the section to the project's `pipeline.yaml`:

```yaml
sync:
  enabled: true
  transport: automerge
  websocket_url: ws://interpres-pc:3030
  storage_path: .interpres/automerge
  blob_storage_path: .interpres/review-blobs
  connect_timeout_seconds: 0.75
```

The blob HTTP endpoint is derived from `websocket_url` by default (`ws` becomes
`http`, `wss` becomes `https`, and the path is `/blobs/`). If a reverse proxy
routes it elsewhere, set an explicit base endpoint such as
`blob_url: https://interpres.example/blobs`.

`storage_path` is resolved relative to the project configuration. A missing or
unreachable WebSocket server does not prevent opening, reading, or editing the
project. Interpres writes locally and tries again on later reviewer operations.

## Run the private sync server

From the repository root:

```text
docker compose up -d interpres-sync
docker compose logs -f interpres-sync
```

The named Docker volume is mounted at the server's `DATA_DIR=/data`, so both
Automerge documents and content-addressed review blobs survive container
replacement. Blob uploads are bounded to 50 MiB by default; set
`MAX_BLOB_BYTES` on the server to change that limit. Do not use the public
Automerge demo server for project data.

The bundled server uses the official Automerge Repo filesystem and WebSocket
adapters pinned to the same versions as the client. It is intentionally simple
and has no application-level
authentication. Expose it only on a trusted private network or place an
authenticated TLS reverse proxy in front of it.

## Tailscale example

Tailscale is external to Interpres. On the PC hosting Docker, make port 3030
reachable only through the tailnet/firewall policy. Then configure both devices
with the PC's MagicDNS name:

```yaml
sync:
  enabled: true
  transport: automerge
  websocket_url: ws://interpres-pc:3030
```

If a TLS proxy or Tailscale HTTPS endpoint terminates TLS, use its normal secure
WebSocket URL instead:

```yaml
sync:
  enabled: true
  transport: automerge
  websocket_url: wss://interpres-pc.example-tailnet.ts.net
```

There is no Tailscale-specific code or hostname assumption in Interpres.

## Continue reviewing

The reviewer header now includes **Continue**. The `/api/continue` endpoint and
`ReviewRepository.next_reviewable_chunk()` scan synchronized editorial state in
canonical chunk order. A chunk is complete only when it has one approved head
based on the current machine final. The first missing, stale, draft, or
conflicted chunk is returned.

## Known limitations of this milestone

- Only complete review-ready bundles are distributed. Incomplete runs,
  superseded attempts, unrelated pipeline cache entries, retrieval indexes,
  and provider/runtime scratch remain local.
- Synchronization is opportunistic during reviewer operations rather than a
  permanently running background daemon.
- Project YAML and source corpora are not materialized from Automerge. Keep the
  same Git project configuration on both machines; the source corpus is still
  required on any device that will preprocess or run the pipeline, but a
  review-only device can use the synchronized canonical chunk in the bundle.
- The simple sync server provides persistence and transport, not authorization
  or end-to-end encryption.

Recommended next work is richer UI for comparing each conflict head before
reconciliation and optional authenticated blob transport for deployments that
cannot rely on a private network.
