---
name: milvus-server-launch
description: Launch, stop, switch, and health-check a local Milvus standalone server via Docker Compose. Three variants are provided — a stable 2.6 release (milvusdb/milvus:v2.6.25), a 3.0 release (milvusdb/milvus:v3.0.7), and a master development build (milvusdb/milvus:master-20261221-b239d529) — each with its own docker-compose.yml and milvus.yaml. Use when the user asks to start/restart/stop a local Milvus server, switch between the 2.6, 3.0, and master standalone deployments, check whether the local Milvus is healthy, or reset local Milvus data. Also use whenever another skill or workflow needs a live local Milvus standalone instance (e.g. real-run verification against localhost:19530).
---

# Launch Local Milvus Standalone Server

Each variant is a self-contained Docker Compose project (etcd + MinIO + Milvus
standalone) with its own `milvus.yaml` mounted into the container.

## Layout

- `2.6/` — `milvusdb/milvus:v2.6.25`
- `3.0/` — `milvusdb/milvus:v3.0.7`
- `master/` — `milvusdb/milvus:master-20261221-b239d529`

All variants mount `<variant>/milvus.yaml` to `/milvus/configs/milvus.yaml`
and persist data under `<variant>/volumes/`. That `volumes/` directory is
created on startup and holds runtime data (etcd, MinIO, and Milvus files) —
it is gitignored and must never be committed.

## Critical rule: variants are mutually exclusive

All compose projects use the **same fixed container names**
(`milvus-etcd`, `milvus-minio`, `milvus-standalone`), the **same ports**
(19530, 9091, 2379, 9000/9001), and the same `milvus` Docker network.
Only one variant can run at a time. **Never start a second server while one
is already running.**

## Auto-switch policy (decide before doing anything)

Always start from the *requested variant* (what the caller needs: `2.6`,
`3.0`, or `master`). **如果调用方没有指定版本，requested variant 默认为
`master`。** Then inspect what is actually running:

```bash
docker ps --filter name=milvus-
```

A running `milvus-standalone` container is identified by its image tag
(`milvusdb/milvus:v2.6.25` → `2.6` variant, `milvusdb/milvus:v3.0.7` → `3.0`
variant, `milvusdb/milvus:master-*` → `master` variant). Then decide:

| Running variant | Requested variant | Action |
|---|---|---|
| older (2.6/3.0) healthy | `master` | **Auto-switch**: `docker compose down` in the running variant's directory, then start `master`. Do not ask. |
| `2.6` healthy | `3.0` | **Auto-switch**: `cd 2.6 && docker compose down`, then start `3.0`. Do not ask. |
| newer (3.0/master) healthy | `2.6` | **Do NOT switch.** Reuse the running server — newer Milvus is backward compatible and supports every 2.6 feature. |
| `master` healthy | `3.0` | **Do NOT switch.** Reuse the running `master` server — master is a superset of 3.0. |
| same as requested | same as requested | Reuse; do nothing. |
| nothing running | either | Start the requested variant. |
| any variant, unhealthy | either | Do not start another instance. Report and inspect `docker logs milvus-standalone --tail 100` first. |

A server is healthy when `curl -sf http://localhost:9091/healthz` prints OK.

## Start a variant

Pick the directory that matches the image you want to run:

- 想要 `master` 镜像 → 进入 `master/` 目录启动
- 想要 `3.0` 镜像 → 进入 `3.0/` 目录启动
- 想要 `2.6` 镜像 → 进入 `2.6/` 目录启动

**如果调用方没有指定版本（只说"启动本地 Milvus"等），默认按 `master` 变体处理** —
按 `master/` 目录启动。请求 `2.6`/`3.0`/`master` 中的某一个才按对应目录处理。

```bash
cd milvus-server-launch/master   # 未指定版本时默认 master；指定了 2.6 或 3.0 就进对应目录
docker compose up -d
```

Wait for health (compose healthcheck has a 90s start period):

```bash
curl -sf http://localhost:9091/healthz   # prints OK when ready
```

When healthy, Milvus is reachable at `localhost:19530`.

If stray `milvus-etcd`/`milvus-minio` containers linger from a previous run,
`cd` into the variant directory that owns them and `docker compose down`
first (their data volumes are preserved).

## Common operations

```bash
# Follow server logs
docker compose logs -f standalone

# Stop (data under ./volumes is preserved)
docker compose down

# Full data reset for this variant (destroys that variant's local data)
docker compose down && rm -rf volumes
```

## Troubleshooting

- **Port/name conflicts on start** — the other variant (or a stale container)
  is still up; `docker ps --filter name=milvus-`, then `docker compose down`
  in the owning variant's directory.
- **Health check failing after ~90s** — inspect
  `docker compose logs --tail 100 standalone` and confirm etcd/MinIO are
  healthy (`docker ps --filter name=milvus-`).
- **Config changes** — edit `<variant>/milvus.yaml`, then
  `docker compose restart standalone` (the file is bind-mounted, no rebuild
  needed).
