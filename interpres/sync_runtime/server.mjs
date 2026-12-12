import { createServer } from "node:http"
import { createHash, randomBytes } from "node:crypto"
import { mkdir, readFile, rename, stat, writeFile } from "node:fs/promises"
import os from "node:os"
import path from "node:path"
import process from "node:process"
import { Repo } from "@automerge/automerge-repo"
import { WebSocketServerAdapter } from "@automerge/automerge-repo-network-websocket"
import { NodeFSStorageAdapter } from "@automerge/automerge-repo-storage-nodefs"
import { WebSocketServer } from "ws"

const port = Number(process.env.PORT || 3030)
const dataDir = process.env.DATA_DIR || ".interpres-sync-server"
const maxBlobBytes = Number(process.env.MAX_BLOB_BYTES || 50 * 1024 * 1024)
const blobRoot = path.join(dataDir, "blobs")
const socketServer = new WebSocketServer({ noServer: true })
const adapter = new WebSocketServerAdapter(socketServer, 60_000)
const repo = new Repo({
  network: [adapter],
  storage: new NodeFSStorageAdapter(dataDir),
  peerId: `interpres-sync-${os.hostname()}`,
  sharePolicy: async () => false,
})
function send(response, status, body = "") {
  response.writeHead(status, { "content-type": "text/plain; charset=utf-8" })
  response.end(body)
}

function blobPath(digest) {
  return path.join(blobRoot, digest.slice(0, 2), digest)
}

async function exists(target) {
  try {
    await stat(target)
    return true
  } catch (error) {
    if (error?.code === "ENOENT") return false
    throw error
  }
}

async function readBounded(request) {
  const declared = Number(request.headers["content-length"] || 0)
  if (declared > maxBlobBytes) throw Object.assign(new Error("blob is too large"), { status: 413 })
  const chunks = []
  let total = 0
  for await (const chunk of request) {
    total += chunk.length
    if (total > maxBlobBytes) throw Object.assign(new Error("blob is too large"), { status: 413 })
    chunks.push(chunk)
  }
  return Buffer.concat(chunks)
}

async function handleHttp(request, response) {
  const url = new URL(request.url || "/", "http://interpres.local")
  if (url.pathname === "/" || url.pathname === "/health") {
    send(response, 200, "Interpres Automerge sync server is running\n")
    return
  }
  const match = /^\/blobs\/([0-9a-f]{64})$/.exec(url.pathname)
  if (!match) {
    send(response, 404, "Not found\n")
    return
  }
  const digest = match[1]
  const target = blobPath(digest)
  if (request.method === "HEAD") {
    send(response, (await exists(target)) ? 200 : 404)
    return
  }
  if (request.method === "GET") {
    try {
      const bytes = await readFile(target)
      response.writeHead(200, {
        "content-type": "application/json",
        "content-length": bytes.length,
        "cache-control": "public, immutable, max-age=31536000",
      })
      response.end(bytes)
    } catch (error) {
      if (error?.code === "ENOENT") send(response, 404, "Blob not found\n")
      else throw error
    }
    return
  }
  if (request.method === "PUT") {
    if (await exists(target)) {
      request.resume()
      send(response, 204)
      return
    }
    const bytes = await readBounded(request)
    if (createHash("sha256").update(bytes).digest("hex") !== digest) {
      send(response, 400, "Content digest mismatch\n")
      return
    }
    await mkdir(path.dirname(target), { recursive: true })
    const temporary = `${target}.${process.pid}.${randomBytes(6).toString("hex")}.tmp`
    await writeFile(temporary, bytes, { flag: "wx" })
    await rename(temporary, target)
    send(response, 201, "Stored\n")
    return
  }
  response.writeHead(405, { allow: "GET, HEAD, PUT" })
  response.end()
}

const server = createServer((request, response) => {
  void handleHttp(request, response).catch(error => {
    if (!response.headersSent) send(response, Number(error?.status || 500), `${error?.message || error}\n`)
    else response.destroy(error)
  })
})
server.on("upgrade", (request, socket, head) => {
  socketServer.handleUpgrade(request, socket, head, websocket => {
    socketServer.emit("connection", websocket, request)
  })
})

async function shutdown() {
  adapter.disconnect()
  socketServer.close()
  server.close()
  await repo.shutdown()
}

process.on("SIGINT", () => void shutdown().finally(() => process.exit(0)))
process.on("SIGTERM", () => void shutdown().finally(() => process.exit(0)))
server.listen(port, "0.0.0.0", () => process.stdout.write(`Listening on port ${port}\n`))
