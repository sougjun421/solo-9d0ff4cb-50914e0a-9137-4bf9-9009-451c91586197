# 多架构镜像发布页 · 内置 OCI Distribution 只读拉取

CI 的 amd64 / arm64 镜像分批推入本地 OCI Image Layout 后，运维在网页上为一个
**已有标签**选取两份清单，系统核对两份镜像配置中的架构与
`org.opencontainers.image.revision`（同一源码提交），并对清单及其引用的全部
blob（config + layers）做**分块**大小与摘要校验。全部通过后才生成多架构索引并
原子地拨动标签；任何一步失败都保留现役标签。

发布服务同时暴露 **OCI Distribution Specification 只读拉取接口**（`/v2/...`），
隔离集群节点可直接 `docker pull` 离线发布主机上的现役多架构索引；换版后旧索引
及其全部引用仍可按摘要拉取，且摘要访问有严格的“本仓库已发布”授权边界。

## 快速开始

```bash
docker compose up --build
# 打开发布页 http://localhost:8000
# 拉取现役索引（明文 HTTP 需先配置 insecure-registries，见下）
curl -s http://localhost:8000/v2/ -D - -o /dev/null
docker pull localhost:8000/demo:latest
```

首次启动时容器会在数据卷中生成样例 layout（`demo` 仓库）：

| 标签 | 说明 |
| --- | --- |
| `demo:latest` | 现役标签，指向 v1.0.0 的多架构索引（revision A） |
| `demo:1.1.0-amd64` / `demo:1.1.0-arm64` | 同一提交（revision B），可用于一次正常发布 |
| `demo:1.2.0-amd64` / `demo:1.2.0-arm64` | **故意**来自不同提交，用于演示同提交核对失败 |

明文 HTTP 的 Docker daemon 需要把发布主机加入
`/etc/docker/daemon.json` 的 `"insecure-registries": ["<发布主机>:8000"]`
后重启 Docker；containerd 则配置对应的 `config_path` /
`server = "http://..."`。生产建议在发布主机前置 TLS 反向代理。

本地运行（无 Docker）：

```bash
pip install -r requirements.txt
python tools/make_sample_layout.py /tmp/layout --if-empty
python -m app.server --layout /tmp/layout --host 0.0.0.0 --port 8000
```

## OCI Distribution 只读拉取（`/v2/`）

仓库名与 layout 中带前缀的引用一一对应：引用 `demo:latest` 即
Distribution 仓库 `demo` + 标签 `latest` → `/v2/demo/manifests/latest`。
带端口的主机前缀也能正确切分（`rsplit(":", 1)`），例如
`registry.local:5000/demo:latest`。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET/HEAD | `/v2/`、`/v2` | 版本探测，200 + `Docker-Distribution-Api-Version: registry/2.0` |
| GET/HEAD | `/v2/<name>/manifests/<reference>` | 索引或清单；`<reference>` 为标签或 `sha256:<hex>` 摘要 |
| GET/HEAD | `/v2/<name>/blobs/<digest>` | config / layer 等 blob（`application/octet-stream`，GET 流式 `send_file`） |
| GET | `/v2/_catalog` | 附加：可见仓库列表 |
| GET | `/v2/<name>/tags/list` | 附加：该 layout 中此前缀下的标签 |

约定与实测行为：

- **按标签返回当前已提交的多架构索引**：`GET /v2/demo/manifests/latest`
  返回当前 `index.json` 中该标签指向的索引原始字节（不重新序列化）。
- **原始内容 + 媒体类型 + 摘要**：GET body 与磁盘 blob 逐字节一致；GET/HEAD
  都带准确的 `Content-Type`（索引 / 清单用各自 OCI 媒体类型，blob 用
  `application/octet-stream`）、`Docker-Content-Digest: sha256:…` 与
  `Content-Length`。HEAD 无 body，但头与 GET 对齐。
- **换版后旧版本仍可按摘要拉取**：每次成功提交都会把新索引记入持久化
  “发布台账”，并把被替换的旧索引一并补记；旧索引 → 子清单 → config/layer
  的整条引用闭包都可在**原仓库**按摘要 GET/HEAD。blob 文件只增不删。
- **重启不丢**：台账是 layout 目录内原子写入的
  `.release-ledger.json`（随 compose 的 `oci-data` 卷持久化）。启动时还会把
  当前所有“现役索引标签”收养进台账，因此样例自带的 `demo:latest` 在第一次
  换版后、以及重启后都持续可按摘要拉取。
- **摘要授权边界（按仓库隔离）**：对 `/v2/<name>/...` 的**摘要**请求，只接受
  该仓库“现役索引标签 ∪ 台账中曾发布索引”的传递引用闭包。闭包沿
  索引的 `manifests[]`、清单的 `config` 与 `layers[]`（支持嵌套索引 /
  Docker 媒体类型 / 缺省 mediaType 嗅探）计算。于是：
  - 候选清单及其 config/层（如未发布的 `1.1.0-*`、`1.2.0-*`）→ **404**；
  - 只 `write_blob` 但未成功提交的冲突/失败索引孤儿 → **404**；
  - 手工放进卷里的任意 blob → **404**；
  - 仅属于**其他仓库**发布闭包的摘要，在本仓库路径下 → **404**
    （底层 blob 存储虽共享，授权按仓库独立计算；若两仓库恰好引用同一摘要，
    则该内容因本仓库自身也引用而合法可见）。
- 标签请求仍按 `index.json` 当前标签解析（Distribution 的标签语义）；
  严格的“只认已发布”边界按需求作用于**摘要请求**。

发布页新增“现役索引拉取链接”区块，服务端首屏直出（不依赖 JS）：每条现役
索引给出 `/v2/<repo>/manifests/<tag>` 链接、按摘要的永久链接，以及
`docker pull <Host>/<repo>:<tag>`（点击命令可复制）；标签表行内也有
“OCI 拉取”链接。`Host` 取请求头，可用环境变量 `PUBLIC_REGISTRY_HOST` 覆盖。

## 使用流程

1. 打开页面，"标签现状" 列出所有标签的当前摘要、类型、架构与 revision；
   点 "查看索引/清单" 可查看当前索引 JSON 及两架构清单的摘要；顶部
   "现役索引拉取链接" 给出对应的 OCI Distribution / `docker pull` 链接。
2. 在 "发起发布" 选择目标标签与 amd64 / arm64 两份清单。表单下方显示
   **提交时期望的标签摘要**（即选清单时所见）。
3. 点 "校验并发布"。发布在后台异步进行，"发布记录" 实时显示进度
   （已校验文件数 / 当前 blob 字节进度）。验层期间现役标签照常可查，
   其他发布照常提交。
4. 结果：
   - **完成**：标签已指向新索引（两架构同提交、全部 blob 校验通过），
     新索引写入发布台账，其全部内容立即可经 `/v2/` 拉取。
   - **失败**：缺层 / 摘要或大小不符 / 架构不符 / 两架构不同提交等，
     现役标签与台账不变。
   - **冲突·需刷新**：提交时标签摘要与选择时所见不同（期间有人抢先发布），
     现役标签保持为他人发布的结果，页面提示刷新；冲突时预写的索引不会进
     台账，按摘要拉取返回 404。

## 实现要点

```
app/oci.py        OCI layout 读写原语
app/registry.py   OCI Distribution 只读端点 + 持久化发布台账 + 仓库级信任闭包
app/releases.py   后台发布流水线（验层 → 同提交核对 → 建索引 → 拨标签 → 记账）
app/server.py     Flask 路由（页面 + JSON API + 挂载 /v2）
app/sampledata.py 样例 layout 生成（demo 仓库，含故意的不同提交对）
tools/make_sample_layout.py  样例生成 CLI（compose 启动时调用）
tests/test_release.py        发布流水线端到端测试（11）
tests/test_registry.py       /v2 拉取 / 授权 / 持久化测试（17）
```

- **分块校验**：`OciLayout.verify_blob` 以 1 MiB 块流式读取 blob，累计
  sha256 与字节数，与描述中的 digest / size 比对；清单本体、config、每个
  layer 都校验，进度写入任务供页面轮询。
- **同提交核对**：架构取镜像 config 的 `architecture`，revision 取 config
  label `org.opencontainers.image.revision`（缺失时回退到清单同名注解）；
  两份清单 revision 必须非空且相等。
- **失败保留现役标签**：校验、建索引、写索引 blob 全部完成后才触碰
  `index.json`；blob 与 `index.json` 都走临时文件 + `os.replace` 原子替换，
  任何前置失败都不会改动现役标签。
- **乐观并发**：提交时在索引锁内重读 `index.json`，比较标签当前摘要与
  `expected_tag_digest`（选清单时所见），不一致则拒绝并提示刷新；
  验层阶段不持锁，因此现役标签可查、其他发布可并行提交，只有最后的
  拨标签被串行化。
- **索引产物**：`application/vnd.oci.image.index.v1+json`，两条
  descriptor 各带 `platform: {architecture, os}`，索引注解写入 revision。
- **拉取授权与发布台账**：见上节；台账写入同样是临时文件 + `os.replace`
  原子替换并加进程内锁，损坏时降级为空台账而不拖垮服务（现役标签仍受信）。

## API（页面 / 管理）

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/` | 发布页（服务端直出现役索引拉取链接） |
| GET | `/api/overview` | 标签现状 + 候选清单；索引标签附 `manifest_url` / `pull_url` / `digest_url` / `pull_command` |
| GET | `/api/tags/<name>` | 标签当前描述符；索引标签附索引 JSON 与两架构清单摘要 |
| POST | `/api/releases` | `{tag, amd64, arm64, expected_tag_digest}` → 202 + 任务 |
| GET | `/api/releases` | 任务列表（状态 / 进度 / 结果） |
| GET | `/api/releases/<id>` | 单个任务详情 |

## 测试与实测结果

```bash
pip install -r requirements.txt pytest
python -m pytest tests/ -v
```

**28 个测试全部通过**（本机 Debian 12 + Python 3.11.2 + Flask 3.1.3 +
pytest 9.2.0，约 6.8s）：

- 原有 **11 个发布流水线测试**全部保持通过（页面 / 概览 / 标签详情、正常
  发布、缺层、层损坏、revision 不符、架构选反、交错发布冲突、过期
  expected digest）。
- 新增 **17 个 `/v2` 测试**全部通过，覆盖：
  - `/v2/` 与 `/v2` 探测、探测 HEAD 空 body 与版本头；
  - 按标签 GET 现役索引且 body 为原始字节、`Content-Type` 精确等于 OCI
    索引类型、`Docker-Content-Digest` 正确；HEAD 头对齐且无 body；
  - 按摘要 GET/HEAD 索引；索引下两个架构清单及其 config、每层 blob 全部
    可拉，blob body 的 sha256 与摘要一致、HEAD `Content-Length` 正确；
  - 发布 1.1.0 后标签指向新索引，**旧索引及其整条闭包仍 200**；
  - **“重启”（用同一 layout 重新 `create_app`）后**新旧索引与旧闭包仍 200，
    且 `.release-ledger.json` 确实落盘；
  - 候选（1.1.0 / 1.2.0）清单摘要与其独有 config/层 → 404；
  - 卷上未发布的手工 blob、从未提交的孤儿索引、全 0 摘要 → 404；
  - 发布到 `other:latest` 后，其闭包在 `other` 下可拉、在 `demo` 下 404；
  - 页面含 `/v2/demo/manifests/latest`、完整新索引摘要链接与 `docker pull`；
  - `/v2/_catalog` 与 `/v2/demo/tags/list`。

另用**真实 HTTP 服务 + curl**（按 Dockerfile 的 CMD：样例生成
`--if-empty` 后 `python -m app.server --host 0.0.0.0 --port 8000`）实测：

- `GET /v2/` → `200` + `Docker-Distribution-Api-Version: registry/2.0`；
- `GET/HEAD /v2/demo/manifests/latest` 头：
  `Content-Type: application/vnd.oci.image.index.v1+json`、
  `Docker-Content-Digest: sha256:bd1e0bab…`、`Content-Length: 586`，
  HEAD body 为 0 字节；
- 1.5 MiB 大层 `GET /v2/demo/blobs/sha256:dd87866c…` 返回
  `Content-Length: 1576960`、`Content-Type: application/octet-stream`，
  落盘后 `sha256sum` 与摘要逐字符一致；
- 经 `/api/releases` 把 `demo:latest` 换到 1.1.0 后，脚本遍历旧索引闭包
  （9 个摘要）逐一拉取，**0 失败**；`/v2/demo/manifests/latest` 摘要变为
  新索引 `sha256:c4fd6e29…`；未发布的 1.2.0 清单摘要 → 404；
- **真实杀掉进程并重新启动**同一数据卷后：旧索引、新索引、旧闭包全部仍
  `200`，latest 仍指向新索引，页面仍含现役与新摘要拉取链接；
- 用真实 OCI 客户端 **oras-py 0.2.44**（`OrasClient(insecure=True)`）走标准
  Distribution 调用：成功取到多架构索引、amd64/arm64 子清单，并对每个
  config/layer 完成 `get_blob(head=True)` 与 GET，GET body 的 sha256 全部
  等于 `Docker-Content-Digest`；
- 额外手工验证：嵌套仓库名 `a/b:latest` 路由正常；descriptor 缺
  `mediaType` 时可按 JSON 结构嗅探并继续授权其子内容。

## 未完成项 / 限制

- **本沙箱内没有 docker / dockerd / socket，且容器运行时禁用了嵌套用户命名
  空间**（`unshare -Urm` → `Operation not permitted`，无
  newuidmap/rootlesskit/slirp），因此**未能在本机字面执行
  `docker compose up --build`**。已做到的核对：`docker-compose.yml` 通过
  YAML 解析并新增 `/v2/` 健康检查；Dockerfile 无需改动（`COPY app ./app`
  会带上新 `registry.py`，且未新增第三方依赖）；compose 的两条实际启动
  命令（样例 `--if-empty` 生成/跳过 + `app.server` 绑定
  `0.0.0.0:8000`）已用 Python 3.11 在宿主按原样实跑并通过上述 curl/oras
  验证。具备 Docker 的环境中 `docker compose up --build` 应可直接使用，
  这一步仍建议在目标机最终确认。
- 未用真正的 `docker` CLI / daemon 跑过端到端 `docker pull`（本环境无
  daemon）；已用 oras 客户端覆盖等价的 Distribution 拉取序列。
- 仅实现只读拉取；未实现 push / 上传 / mount / delete。
- 使用 Flask 内置服务器（`threaded=True`），面向内网工具定位；生产部署建议
  换 gunicorn / waitress，并置于 TLS 反向代理之后。
- 无认证鉴权，需放在受信网络或反向代理之后；`/v2/` 同样无鉴权。
- 候选 / 架构标签只要仍作为当前 `index.json` 标签存在，按**标签**请求仍会
  解析（Distribution 标签语义）；需求要求严格收口的是**摘要**请求，摘要
  授权已限定为“本仓库现役或曾发布索引及其引用”。若希望连候选标签也禁止
  经 `/v2` 拉取，可在标签分支再加同一信任闭包校验（一行判断）。
- 候选清单只枚举 `index.json` 顶层的 image manifest（未递归索引内嵌清单）；
  发布任务的内存历史重启即清空，但**摘要授权台账独立持久化**，不受影响。
- 孤儿 blob（如冲突后未引用的索引）与台账中的历史摘要暂不做 GC。
