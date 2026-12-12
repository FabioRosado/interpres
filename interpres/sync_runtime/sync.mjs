import * as Automerge from "@automerge/automerge"
import {
  Repo,
  parseAutomergeUrl,
  stringifyAutomergeUrl,
} from "@automerge/automerge-repo"
import { WebSocketClientAdapter } from "@automerge/automerge-repo-network-websocket"
import { NodeFSStorageAdapter } from "@automerge/automerge-repo-storage-nodefs"
import { createHash, randomBytes } from "node:crypto"
import { mkdir, readFile, rename, rm, writeFile } from "node:fs/promises"
import path from "node:path"
import process from "node:process"

const sleep = milliseconds => new Promise(resolve => setTimeout(resolve, milliseconds))

function digestBytes(label, projectId) {
  return new Uint8Array(createHash("sha256").update(`${label}:${projectId}`).digest())
}

function documentIdentity(projectId) {
  const url = stringifyAutomergeUrl({ documentId: digestBytes("interpres-doc-v1", projectId) })
  return parseAutomergeUrl(url)
}

function bootstrapDocument(projectId) {
  const actor = Buffer.from(digestBytes("interpres-actor-v1", projectId)).toString("hex")
  return Automerge.change(
    Automerge.init({ actor }),
    { time: 0, message: "Initialize Interpres project state v1" },
    doc => {
      doc.schemaVersion = 1
      doc.projectId = projectId
      doc.revisionRecords = {}
      doc.projectManifests = {}
      doc.workspaceHints = {}
      doc.artifactIndex = {}
    },
  )
}

async function readRequest() {
  const chunks = []
  for await (const chunk of process.stdin) chunks.push(chunk)
  const raw = Buffer.concat(chunks).toString("utf8")
  return raw.trim() ? JSON.parse(raw) : {}
}

function addRecords(handle, records) {
  if (!records.length) return
  handle.change(
    doc => {
      for (const item of records) {
        const key = `${item.revision_id}:${item.content_digest}`
        const existing = doc.revisionRecords[key]
        if (existing !== undefined && existing !== item.canonical_json) {
          throw new Error(`Automerge record-key collision: ${key}`)
        }
        doc.revisionRecords[key] = item.canonical_json
      }
    },
    { message: "Import append-only Interpres editorial revisions" },
  )
}

function addProjectManifest(handle, manifest) {
  if (!manifest || typeof manifest !== "object" || Array.isArray(manifest)) return
  const canonical = String(manifest.canonical_json || "")
  const digest = String(manifest.content_digest || "")
  if (!canonical || !digest) return
  handle.change(
    doc => {
      if (doc.projectManifests[digest] === undefined) {
        doc.projectManifests[digest] = canonical
      }
    },
    { message: "Record Interpres project metadata manifest" },
  )
}

function sha256(bytes) {
  return createHash("sha256").update(bytes).digest("hex")
}

function blobEndpoint(request) {
  if (request.blob_url) {
    const explicit = new URL(String(request.blob_url))
    explicit.pathname = `${explicit.pathname.replace(/\/$/, "")}/`
    explicit.search = ""
    explicit.hash = ""
    return explicit
  }
  if (!request.websocket_url) return null
  const derived = new URL(String(request.websocket_url))
  derived.protocol = derived.protocol === "wss:" ? "https:" : "http:"
  derived.pathname = "/blobs/"
  derived.search = ""
  derived.hash = ""
  return derived
}

function artifactBlobPath(root, digest) {
  return path.join(root, digest.slice(0, 2), `${digest}.json`)
}

async function prepareLocalArtifacts(artifacts) {
  const valid = []
  const errors = []
  for (const item of artifacts) {
    const key = String(item?.key || "")
    const digest = String(item?.digest || "")
    const localPath = String(item?.path || "")
    try {
      if (!key || !/^[0-9a-f]{64}$/.test(digest) || !localPath) {
        throw new Error("invalid local artifact descriptor")
      }
      const bytes = await readFile(localPath)
      if (sha256(bytes) !== digest) throw new Error("local artifact digest mismatch")
      valid.push({ key, digest, path: localPath, bytes })
    } catch (error) {
      errors.push({ key, digest, message: String(error?.message || error) })
    }
  }
  return { valid, errors }
}

function addArtifacts(handle, artifacts) {
  if (!artifacts.length) return
  handle.change(
    doc => {
      for (const item of artifacts) {
        const existing = doc.artifactIndex[item.key]
        if (existing !== undefined && existing !== item.digest) {
          throw new Error(`Automerge artifact-key collision: ${item.key}`)
        }
        doc.artifactIndex[item.key] = item.digest
      }
    },
    { message: "Index immutable Interpres review artifacts" },
  )
}

async function requestWithTimeout(url, options, timeoutMs) {
  return fetch(url, {
    ...options,
    signal: AbortSignal.timeout(Math.max(1_000, timeoutMs * 4)),
  })
}

async function uploadArtifacts(artifacts, endpoint, timeoutMs) {
  if (!endpoint) return []
  return (
    await Promise.all(
      artifacts.map(async item => {
        try {
          const url = new URL(item.digest, endpoint)
          const probe = await requestWithTimeout(url, { method: "HEAD" }, timeoutMs)
          if (probe.ok) return null
          const response = await requestWithTimeout(
            url,
            {
              method: "PUT",
              headers: { "content-type": "application/json" },
              body: item.bytes,
            },
            timeoutMs,
          )
          if (!response.ok) throw new Error(`blob upload returned HTTP ${response.status}`)
          return null
        } catch (error) {
          return {
            key: item.key,
            digest: item.digest,
            message: String(error?.message || error),
          }
        }
      }),
    )
  ).filter(Boolean)
}

async function materializeArtifacts(index, request, localArtifacts, endpoint, timeoutMs) {
  const prefix = String(request.artifact_prefix || "")
  const root = String(request.blob_storage_dir || "")
  if (!prefix || !root) return { available: [], errors: [] }
  const localByDigest = new Map(localArtifacts.map(item => [item.digest, item]))
  const available = []
  const errors = []
  const entries = Object.entries(index || {})
    .filter(([key]) => key.startsWith(prefix))
    .sort(([left], [right]) => left.localeCompare(right))
  let cursor = 0
  async function materializeNext() {
    const entryIndex = cursor++
    if (entryIndex >= entries.length) return
    const [key, rawDigest] = entries[entryIndex]
    const digest = String(rawDigest || "")
    try {
      if (!/^[0-9a-f]{64}$/.test(digest)) throw new Error("invalid artifact digest")
      const local = localByDigest.get(digest)
      if (local) {
        available.push({ key, digest, path: local.path, local: true })
        return await materializeNext()
      }
      if (!endpoint) throw new Error("no blob endpoint is configured")
      const response = await requestWithTimeout(
        new URL(digest, endpoint),
        { method: "GET" },
        timeoutMs,
      )
      if (!response.ok) throw new Error(`blob download returned HTTP ${response.status}`)
      const bytes = Buffer.from(await response.arrayBuffer())
      if (sha256(bytes) !== digest) throw new Error("downloaded artifact digest mismatch")
      const destination = artifactBlobPath(root, digest)
      await mkdir(path.dirname(destination), { recursive: true })
      const temporary = `${destination}.${process.pid}.tmp`
      await writeFile(temporary, bytes)
      await rm(destination, { force: true })
      await rename(temporary, destination)
      available.push({ key, digest, path: destination, local: false })
    } catch (error) {
      errors.push({ key, digest, message: String(error?.message || error) })
    }
    await materializeNext()
  }
  await Promise.all(
    Array.from({ length: Math.min(4, entries.length) }, () => materializeNext()),
  )
  return {
    available: available.sort((left, right) => left.key.localeCompare(right.key)),
    errors: errors.sort((left, right) => left.key.localeCompare(right.key)),
  }
}

async function loadHandle(repo, projectId, timeoutMs) {
  const { documentId } = documentIdentity(projectId)
  const controller = new AbortController()
  const timer = setTimeout(
    () => controller.abort(new Error("local/remote Automerge document unavailable")),
    Math.max(50, timeoutMs),
  )
  try {
    return await repo.find(documentId, { signal: controller.signal })
  } catch {
    // Every repository shares the deterministic bootstrap history, but future
    // changes need a device-local actor to avoid duplicate sequence numbers.
    const local = Automerge.clone(bootstrapDocument(projectId), {
      actor: randomBytes(32).toString("hex"),
    })
    const binary = Automerge.save(local)
    return repo.import(binary, { docId: documentId })
  } finally {
    clearTimeout(timer)
  }
}

async function main() {
  const request = await readRequest()
  const projectId = String(request.project_id || "").trim()
  const storageDir = String(request.storage_dir || "").trim()
  if (!projectId || !storageDir) {
    throw new Error("project_id and storage_dir are required")
  }
  await mkdir(storageDir, { recursive: true })

  const timeoutMs = Math.max(50, Number(request.timeout_ms || 750))
  const network = []
  let websocketAdapter = null
  if (request.websocket_url) {
    websocketAdapter = new WebSocketClientAdapter(String(request.websocket_url), timeoutMs)
    network.push(websocketAdapter)
  }
  const repo = new Repo({
    storage: new NodeFSStorageAdapter(storageDir),
    network,
    saveDebounceRate: 10,
  })

  try {
    const handle = await loadHandle(repo, projectId, timeoutMs)
    const incoming = Array.isArray(request.incoming_documents)
      ? request.incoming_documents
      : []
    for (const encoded of incoming) {
      const remote = Automerge.load(Buffer.from(String(encoded), "base64"))
      handle.update(local => Automerge.merge(local, remote))
    }

    const records = Array.isArray(request.revisions) ? request.revisions : []
    addRecords(handle, records)
    addProjectManifest(handle, request.project_manifest)
    const prepared = await prepareLocalArtifacts(
      Array.isArray(request.review_artifacts) ? request.review_artifacts : [],
    )
    addArtifacts(handle, prepared.valid)
    const endpoint = blobEndpoint(request)
    const uploadErrors = await uploadArtifacts(prepared.valid, endpoint, timeoutMs)

    if (request.websocket_url) {
      // A bounded opportunity for the websocket handshake and document exchange.
      // Failure is deliberately ignored: local storage remains authoritative offline.
      await sleep(timeoutMs)
    }
    await repo.flush([handle.documentId])
    const binary = await repo.export(handle.documentId)
    const doc = handle.doc()
    const revisionRecords = doc && doc.revisionRecords ? doc.revisionRecords : {}
    const materialized = await materializeArtifacts(
      doc?.artifactIndex,
      request,
      prepared.valid,
      endpoint,
      timeoutMs,
    )
    process.stdout.write(
      JSON.stringify({
        schema_version: Number(doc?.schemaVersion || 0),
        project_id: doc?.projectId,
        document_url: handle.url,
        heads: handle.heads(),
        network_connected: Boolean(websocketAdapter?.remotePeerId),
        revision_records: Object.values(revisionRecords),
        project_manifests: Object.values(doc?.projectManifests || {}),
        available_artifacts: materialized.available,
        artifact_errors: [...prepared.errors, ...uploadErrors, ...materialized.errors],
        document: Buffer.from(binary || []).toString("base64"),
      }),
    )
  } finally {
    await repo.shutdown()
  }
}

main().catch(error => {
  process.stderr.write(`${error?.stack || error}\n`)
  process.exitCode = 1
})
