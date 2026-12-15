# Build, test, lint, and generation

Confirm commands against the current `Makefile`, scripts, module files, and applicable `AGENTS.md` before running them.

## Go tests

Milvus server Go tests require both build tags and disabled optimization/inlining for mockey-based patching:

```bash
go test -tags dynamic,test -gcflags="all=-N -l" -count=1 ./internal/proxy/... -run TestName
go test -tags dynamic,test -gcflags="all=-N -l" -count=1 ./internal/querycoordv2/...
```

Run focused packages/tests first. Then use component shortcuts when appropriate:

```bash
make test-proxy
make test-querycoord
make test-querynode
make test-datacoord
make test-datanode
make test-streaming
make test-mixcoord
make test-pkg
```

`make test-go` builds the C++ unittest prerequisites and runs the broad Go suite; it is materially more expensive than a focused package test.

For the separate modules:

```bash
cd pkg && go test -tags dynamic,test -gcflags="all=-N -l" -count=1 ./path/to/package/...
cd client && go test -count=1 ./path/to/package/...
```

The monorepo carries more than the root module. Besides `pkg/` and `client/` (module major version is branch-dependent — `client/v3` on master/3.0, `client/v2` on 2.6; confirm from `go.mod`), there are standalone modules at `tests/go_client/` (client-facing e2e, run from `tests/go_client` with `go test ./testcases/...` against a running Milvus) and `examples/telemetry_demo/`, `examples/telemetry_e2e_test/`. Confirm module ownership from the nearest `go.mod` and run tests from that directory; do not apply root-module package patterns while standing in another module.

## Formatting and static checks

```bash
make fmt
make static-check
make verifiers
```

Use the smallest relevant formatter/linter during iteration. `make verifiers` includes native and Rust checks plus formatting/static analysis and can require a built native tree.

## C++ and Rust

```bash
make build-cpp
make test-cpp
make run-test-cpp filter='SuiteOrTestPattern'
make rustfmt
make rustcheck
```

For a targeted native change, inspect `internal/core/CMakeLists.txt`, the nearest subdirectory CMake file, and existing test targets before selecting a command. Preserve cgo runtime library paths established by `scripts/setenv.sh` or the Make targets.

## Integration and local services

```bash
make integration-test
scripts/start_standalone.sh
scripts/start_cluster.sh
scripts/standalone_embed.sh
scripts/stop_graceful.sh
```

### Run the built binary as a standalone server (embedded etcd + local storage)

The repo scripts either need external services (`start_standalone.sh` assumes
etcd/MinIO/message-queue are up) or Docker (`standalone_embed.sh`). To run the
**locally built** `bin/milvus` with no external dependencies, in the repo root:

1. Build: `make milvus` (build-cpp + build-go). The C++ core `.so` libraries
   land in `internal/core/output/lib/`.
2. Prepare a **complete config directory** and point the server at it. Milvus
   reads its configs from the directory named by `MILVUSCONF`, defaulting to
   `<cwd>/configs/` (`pkg/util/paramtable/base_table.go`, `initConfPath`). It
   does **not** read only `milvus.yaml`: the QueryNode/DataNode segcore init
   also opens `glog.conf` from that dir (`internal/util/initcore/query_node.go`,
   `internal/datanode/index/init_segcore.go`), and the paramtable loads
   `hook.yaml` too. **A partial config dir (e.g. only `milvus.yaml`) makes the
   server exit ~5s after start with `exit status 1`** — the log ends with an
   etcd "connection refused" + "clean session failed" and a raw
   `<configDir>/glog.conf: No such file or directory` line. The reliable recipe
   is a full copy of `configs/` with storage paths overridden in the copy:

   ```bash
   mkdir -p /tmp/milvus-configs
   cp -r configs/ /tmp/milvus-configs/
   # in /tmp/milvus-configs/milvus.yaml change:
   #   localStorage.path: /var/lib/milvus/data/   -> /tmp/milvus/data/
   #   rocksmq.path:      /var/lib/milvus/rdb_data -> /tmp/milvus/rdb_data
   ```

   (The `/var/lib/milvus` defaults are root-owned; a non-root binary dies at
   startup with "local storage layout migration failed, refusing to start" /
   "open /var/lib/milvus/data/.milvus-local-layout.lock: permission denied".)

   Alternative that leaves the checkout clean: keep `MILVUSCONF` unset (the
   repo `configs/` has the full file set) and add a `configs/user.yaml`
   containing only the two path overrides above — `user.yaml` is the last
   (highest-precedence) config file the paramtable reads (`defaultYaml` in
   `base_table.go`) and must stay untracked.
3. Create the embedded-etcd config, e.g. `embedEtcd.yaml`:

   ```yaml
   listen-client-urls: http://0.0.0.0:2379
   advertise-client-urls: http://0.0.0.0:2379
   quota-backend-bytes: 4294967296
   auto-compaction-mode: revision
   auto-compaction-retention: '1000'
   ```

4. Start with these env vars and flags:

   ```bash
   MILVUSCONF=/tmp/milvus-configs \
   DEPLOY_MODE=STANDALONE \
   ETCD_USE_EMBED=true \
   ETCD_CONFIG_PATH=/tmp/milvus/embedEtcd.yaml \
   ETCD_DATA_DIR=/tmp/milvus/etcd \
   COMMON_STORAGETYPE=local \
   LD_LIBRARY_PATH=$PWD/internal/core/output/lib/ \
   ./bin/milvus run standalone --run-with-subprocess
   ```

   (nohup + `> /tmp/milvus-standalone.log 2>&1 &` to run in the background.)

5. Verify: `curl http://localhost:9091/healthz` returns `OK`; gRPC is on
   `:19530`.
6. Stop: kill the `milvus run standalone` processes, or `scripts/stop_graceful.sh`.

Key env/flag rationale:

- `MILVUSCONF` — the config directory the server reads; defaults to `<cwd>/configs/`.
  Must contain the full config set (step 2); a partial dir fails at startup.
- `DEPLOY_MODE=STANDALONE` — **required**: embedded etcd panics under any other
  deploy mode (`pkg/util/paramtable/service_param.go`).
- `ETCD_USE_EMBED=true` + `ETCD_CONFIG_PATH` + `ETCD_DATA_DIR` — in-process etcd
  on `:2379` instead of an external etcd.
- `COMMON_STORAGETYPE=local` — local disk instead of MinIO/S3; data lives under
  the config dir's `milvus.yaml` → `common.storageType: local` →
  `localStorage.path`.
- `LD_LIBRARY_PATH=$PWD/internal/core/output/lib/` — the C++ core libraries the
  binary needs.
- `--run-with-subprocess` — same as `scripts/start_standalone.sh`.

Pitfalls observed in practice:

- The `MILVUSCONF` dir must be a **complete** config dir. A partial dir that
  lacks `glog.conf` (e.g. one containing only `milvus.yaml`) makes the server
  exit ~5s after start with `exit status 1`: the segcore init in the
  QueryNode/DataNode opens `<configDir>/glog.conf` and aborts when it is
  missing. Copy the whole `configs/` (step 2) so `glog.conf`, `hook.yaml`,
  `advanced/`, `cert/`, `pgo/`, `ssl/` are all present; a missing `hook.yaml`
  alone is only a startup warning, not fatal. Verify startup with
  `curl http://localhost:9091/healthz`.
- The `ETCD_CONFIG_PATH` file must exist; the server panics at startup if it is
  missing.
- Clean stale state before (re)starting: remove the etcd data dir, the local
  storage data dir, and the rocksmq data dirs (e.g. `/tmp/milvus/etcd`,
  `/tmp/milvus/data`, `/tmp/milvus/rdb_data*`) so no stale meta carries over.
- A Docker `milvus-standalone` (a release image that does **not** contain
  in-development feature branches) can occupy `:19530`/`:9091` and silently
  serve a different build — stop it first
  (`docker stop milvus-standalone milvus-etcd milvus-minio`) so the local build
  owns the ports.
- With `COMMON_STORAGETYPE=local`, the data dirs come from the `milvus.yaml`
  of the config dir in use — `localStorage.path` (default
  `/var/lib/milvus/data`) and `rocksmq.path` (default `/var/lib/milvus/rdb_data`).
  Both default to root-owned `/var/lib/milvus`, so a non-root `make milvus`
  binary fails at startup with
  `local storage layout migration failed, refusing to start` /
  `open /var/lib/milvus/data/.milvus-local-layout.lock: permission denied`.
  Point both at a user-writable path (e.g. replace every `/var/lib/milvus`
  with `/tmp/milvus` in the config dir's `milvus.yaml`) before launching as a
  normal user; `LD_LIBRARY_PATH` does not affect this.

Integration tests and local deployments can start containers, consume significant resources, or mutate local data. Run them only when authorized and relevant. Prefer bounded, targeted suites or fault injection for behavioral verification.

## Generated artifacts

```bash
make generated-proto-without-cpp
make generate-mockery-proxy
make generate-mockery-querycoord
make generate-mockery-querynode
make generate-mockery-datacoord
make generate-mockery-datanode
make generate-mockery-pkg
```

Select the exact target from the current `Makefile`. Review generator diffs for unrelated churn and never repair generated output manually.

## Verification selection

| Change | Minimum evidence |
|---|---|
| Pure explanation | Source/doc trace; no test required unless validating ambiguity. |
| Local Go logic | Focused test with required tags/gcflags; relevant formatter. |
| Component contract | Focused tests on producer and consumer; component shortcut or broader suite. |
| Error/wire mapping | Focused tests, merr guard/projection tests, whole-repo origin audit; full `make test-go` when required by checkout guidance. |
| Streaming ordering/recovery | Relevant streaming docs and packages, failure/replay trace, focused streaming tests, then `make test-streaming`. |
| C++/cgo behavior | Native unit test plus Go boundary test; audit all native construction/rewrite sites. |
| Generated contract | Regenerate, test all consuming modules, and run repository guards. |
| Cross-component design | All subsystem docs, producer/consumer tests, failure-mode verification, and the broadest practical verifier suite. |
