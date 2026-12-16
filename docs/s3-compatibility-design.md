# baidupan-manager 本地 S3 兼容网关完整设计

## 1. 文档定位

本文档是 `baidupan-manager` S3 兼容网关的实现级设计稿，目标是把前期可行性方案细化为可直接开发的设计。

本文档覆盖：

- 架构设计
- 模块划分
- CLI 命令设计
- 本地配置与状态存储
- S3 鉴权与 Bucket 映射
- 各对象接口的处理流程
- 上传与 Multipart 的实现策略
- 用户实际使用方式
- 从部署到接入客户端的完整操作流程

本文档不覆盖：

- 完整 AWS S3 语义兼容
- 多租户 SaaS 模式
- IAM / STS / Bucket Policy / Versioning 等高级能力

## 2. 设计目标

### 2.1 核心目标

在现有 `bdm-web + bdm-cli + bdm-baidu` 基础上，为 `bdm-cli` 增加一个本地 S3 兼容网关，使 S3 客户端可以通过标准 S3 协议访问百度网盘授权目录。

目标能力：

- 由 `bdm-cli` 启动本地 S3 网关
- 由 `bdm-web` 统一管理 Bucket 与 S3 凭据
- S3 客户端与网关可以部署在同一主机
- 上传下载数据从本机直连百度，不经过远端 Web 服务中转
- 兼容常见 S3 客户端的基础对象读写能力
- 尽量使用纯内存流式处理，减少临时文件读写
- Bucket 与 S3 凭据不做本地持久化缓存

### 2.2 非目标

首版不做：

- 完整 AWS S3 兼容承诺
- 多用户共享一个本地网关
- 远端集中式 S3 网关服务
- 对任意大对象的绝对零落盘保证

## 3. 关键约束

### 3.1 百度上传协议约束

百度网盘上传流程的核心限制是：

1. `precreate` 需要在上传前提交**完整文件分片 MD5 列表**
2. 百度分片大小固定受协议约束
3. `create` 阶段仍需再次提交完整分片 MD5 列表

这意味着：

- 对于通用的 `PutObject` 请求，网关在真正开始向百度上传之前，必须先拿到整个对象的百度分片摘要列表
- 对于通用大文件场景，严格意义上的“一次读取请求体、零缓冲、零落盘、立即上传百度”的 one-pass 直传**无法完全成立**

因此，本设计采用：

- **纯内存优先**
- **受控溢出兜底**
- **尽量不生成最终合并临时文件**

这是在百度协议约束下，最接近“流式直传”的可行实现。

### 3.2 现有项目边界

当前项目架构是：

- `bdm-web`：控制面
- `bdm-cli`：数据面

S3 网关应延续这个边界：

- 远端 Web 服务仍只负责设备鉴权、API Key 校验、百度 Token 下发与刷新
- 远端 Web 服务负责 Bucket、S3 凭据和授权边界的统一管理
- 本地网关负责协议兼容和数据传输
- 本地网关只保存运行态状态，不保存 S3 配置副本

## 4. 总体架构

## 4.1 组件关系

```text
+------------------+          +------------------+          +------------------+
| S3 Client        | <------> | bdm-cli s3 serve | <------> | Baidu Pan API    |
| aws/rclone/restic|  S3 HTTP | Local S3 Gateway |  HTTPS   | pan.baidu.com     |
+------------------+          +------------------+          +------------------+
                                      |
                                      | token refresh / device auth
                                      v
                               +------------------+
                               | bdm-web          |
                               | Control Plane    |
                               +------------------+
```

## 4.2 运行特征

- 网关本地监听 `127.0.0.1` 或指定内网地址
- 网关运行参数（监听地址、端口、缓冲阈值、并发、访问日志等）完全由 `bdm-cli` 自身决定，
  `bdm-web` 不参与配置下发
- S3 客户端只和本地网关通信
- 网关访问百度时直接使用本地 CLI 持有的 API Key / Access Token
- 网关处理请求时直接向 `bdm-web` 实时查询 Bucket 与 S3 凭据配置
- Token 失效时，网关通过现有 CLI Token 刷新逻辑向 `bdm-web` 获取新 Token

## 4.3 设计收益

- 不占用远端 Web 服务带宽
- 不改变现有“控制面远端、数据面本地”的架构思想
- Bucket 与 S3 凭据集中在 `bdm-web` 管理，更符合控制面职责
- 网关运行参数由 `bdm-cli` 自主决定，`bdm-web` 无需感知，职责边界更清晰
- 不存在“Web 已修改但本地尚未同步”的一致性窗口
- 更适合备份工具、挂载工具、同步工具的本机接入模式
- 与现有 CLI 凭据体系天然一致

## 5. 用户可见命令设计

## 5.1 命令组

新增一级子命令组：

```bash
bdm-cli s3 ...
```

建议包含以下子命令。

### 5.1.1 启动网关

```bash
bdm-cli s3 serve
```

用途：

- 启动本地 S3 兼容网关

建议参数（最终由 `bdm-cli` 自身决定，命令行参数仅在显式传入时覆盖默认值）：

- `--host`：监听地址，默认 `127.0.0.1`
- `--port`：监听端口，默认 `19141`
- `--access-log`：是否输出访问日志，默认关闭
- `--memory-threshold-mb`：内存缓冲阈值，默认 `64`
- `--max-concurrency`：最大并发请求数，默认 `4`

### 5.1.2 状态查看

```bash
bdm-cli s3 status
```

展示内容：

- 从 Web 实时读取的 Bucket 列表
- 从 Web 实时读取的 S3 凭据摘要
- 当前 CLI 登录状态
- 百度账号信息
- 授权目录

## 6. 本地配置与状态存储设计

## 6.1 存储位置

复用 CLI 现有配置目录：

- `~/.config/bdm/`，或 `BDM_CLI_CONFIG_DIR` 指定目录

新增子目录：

- `~/.config/bdm/s3/`

## 6.2 存储介质

采用：

- 进程内会话表：保存 Multipart 运行态
- 本地临时 spool 文件：仅在缓冲超过内存阈值时暂存分片内容
- CLI 既有登录态与密钥文件：继续复用，但不新增 S3 专属持久化状态

推荐目录：

- `s3/parts/`

## 6.3 本地数据模型

### 6.3.1 `MultipartUploadState`

| 字段 | 说明 |
| --- | --- |
| `upload_id` | 对外 multipart upload id，唯一 |
| `bucket_name` | Bucket 名 |
| `object_key` | 对象 Key |
| `target_path` | 百度目标路径 |
| `status` | `active / completed / aborted / expired` |
| `storage_mode` | `memory / spool` |
| `created_at` | 创建时间 |
| `expires_at` | 过期时间 |
| `parts` | 当前会话已接收的 part 元数据映射 |

### 6.3.2 `MultipartPartState`

| 字段 | 说明 |
| --- | --- |
| `part_number` | 分片序号 |
| `etag` | 对外 part ETag |
| `size` | part 大小 |
| `storage_mode` | `memory / spool` |
| `sha256_hex` | part 摘要 |

### 6.3.3 不在本地持久化的数据

以下数据不在本地落盘：

- Bucket 列表
- Bucket 到百度目录的映射
- S3 Access Key / Secret Key
- Bucket 权限关系
- Multipart 会话与 part 元数据

这些数据统一由 `bdm-web` 持有，本地网关按请求实时调用。

## 7. Bucket 映射规则

## 7.1 固定模板

每个 Bucket 必须映射到：

```text
/apps/<百度网盘 App Name>/oss/buckets/<bucket-name>
```

示例：

```text
bucket: backups
root_path: /apps/baidupan-manager/oss/buckets/backups
```

对象映射：

```text
s3://backups/foo/bar.txt
-> /apps/baidupan-manager/oss/buckets/backups/foo/bar.txt
```

## 7.2 设计原因

- 保持所有 S3 对象都位于百度应用私有目录下
- 保持与百度授权模型一致
- 降低越权路径处理复杂度
- 方便备份、排障和清理

## 8. 鉴权与实时配置设计

## 8.1 外部鉴权

网关对 S3 客户端使用：

- AWS Signature V4

支持：

- Header 鉴权
- `UNSIGNED-PAYLOAD` 兼容
- 常见 SDK 默认签名流程

首版不支持：

- Presigned URL
- Chunked SigV4 Streaming Payload

## 8.2 网关内部鉴权

网关运行时依赖本地 CLI 已登录状态：

1. 读取本地 `Credentials`
2. 取出 API Key、Access Token、授权目录
3. 若 Access Token 过期或即将过期，调用现有 `TokenManager.refresh`
4. 获取新 Token 后继续访问百度

即：

- 用户不需要再单独配置百度 Token
- 网关不直接持有百度账号密码
- 网关完全依赖现有 CLI 登录态

## 8.3 Bucket 与 S3 凭据管理面

Bucket 与 S3 凭据统一在 `bdm-web` 管理。

`bdm-web` 负责：

- 创建、编辑、停用 Bucket
- 校验 Bucket 名是否合法
- 生成并保存 S3 AK/SK
- 维护凭据与 Bucket 的访问权限关系
- 向本地网关实时提供鉴权与路由上下文

本地网关负责：

- 实时查询配置
- 使用配置完成 S3 协议校验与访问控制

### 8.3.1 建议新增 Web 管理页面

- `S3 网关`
- `Bucket 管理`
- `S3 凭据管理`

建议功能：

- 新建 Bucket
- 查看 Bucket 映射路径
- 启用/停用 Bucket
- 创建 S3 凭据
- 绑定可访问 Bucket
- 吊销 S3 凭据
- 查看凭据最近使用时间与来源 IP

### 8.3.2 建议新增 CLI 实时调用接口

建议新增仅面向已登录 CLI 设备的接口（网关运行参数由 `bdm-cli` 自身决定，不在 Web 下发）。

1. 读取当前可见资源：

- `GET /api/v1/cli/s3/resources`

返回：

- `buckets`
- `credentials_summary`

2. 按请求读取鉴权上下文：

- `POST /api/v1/cli/s3/auth-context`

请求字段建议：

- `access_key`
- `bucket`
- `method`
- `canonical_uri`

返回字段建议：

- `secret_key`
- `credential_status`
- `bucket_permissions`
- `bucket_root_path`

其中：

- `secret_key` 只在 `auth-context` 接口按需返回
- CLI 不做本地持久化保存
- 审计日志中禁止记录明文 `secret_key`

## 8.4 鉴权失败处理

### 对外

- 返回标准 S3 XML 错误
- HTTP 状态码与 S3 常见语义对齐

### 对内

- 若 CLI 未登录，网关启动失败
- 若 API Key 被撤销，下一次 Token 刷新失败，网关返回上游不可用或认证失败
- 若百度授权失效，返回对象操作失败，并提示重新授权
- 若 Web 侧停用了 Bucket 或吊销了 S3 凭据，下一次请求立即生效

## 9. 网关内部模块设计

建议新增目录：

```text
apps/
  cli/
    src/
      bdm_cli/
        commands/
          s3.py
        s3_gateway/
          app.py
          auth.py
          deps.py
          errors.py
          config.py
          db.py
          models.py
          control_plane.py
          storage.py
          routers/
            buckets.py
            objects.py
            multipart.py
          services/
            bucket_service.py
            credential_service.py
            object_service.py
            multipart_service.py
            xml_response.py
```

## 9.1 `commands/s3.py`

职责：

- 注册 `bdm-cli s3` 子命令
- 参数解析
- 调用网关启动逻辑
- 输出本地使用说明

## 9.2 `s3_gateway/app.py`

职责：

- 创建 FastAPI 应用
- 注册路由
- 安装异常处理器
- 装载本地状态存储

## 9.3 `s3_gateway/auth.py`

职责：

- 解析 SigV4
- 校验 AK/SK
- 生成请求上下文
- 按请求调用控制面接口获取鉴权上下文

## 9.4 `s3_gateway/control_plane.py`

职责：

- 调用 `bdm-web` 的 S3 资源接口
- 获取实时 Bucket 与凭据上下文
- 为对象服务提供统一的控制面查询封装

## 9.5 `s3_gateway/storage.py`

职责：

- 提供“纯内存优先、超阈值溢出”的缓冲抽象
- 对单对象上传和 Multipart part 统一管理

推荐提供：

- `AdaptiveBuffer`
- `SpoolHandle`
- `iterate_chunks()`
- `rewind()`
- `cleanup()`

## 9.6 `object_service.py`

职责：

- 路径映射
- `ListObjectsV2`
- `HeadObject`
- `GetObject`
- `PutObject`
- `DeleteObject`

## 9.7 `multipart_service.py`

职责：

- 创建 multipart 会话
- 接收 part
- 组装完整对象逻辑流
- 计算百度分片 MD5 列表
- 执行百度上传与提交
- 清理过期状态

## 10. 接口支持范围

## 10.1 `ListBuckets`

来源：

- `bdm-web` 实时返回的 Bucket 列表

行为：

- 只返回本地已配置并启用的 Bucket

## 10.2 `HeadBucket` / `CreateBucket`

`HeadBucket` 行为：

- 校验 Bucket 是否存在
- 校验当前 AK 是否有访问权限

`CreateBucket` 行为：

- 网关不创建 Bucket，Bucket 由 `bdm-web` 统一管理
- 对已存在且当前 AK 有权访问的 Bucket 幂等返回 `200`，以兼容 rclone 等上传前
  会先调用 `CreateBucket` 以「准备」目标 Bucket 的客户端
- Bucket 不存在或无权限时返回 `NoSuchBucket` / `AccessDenied`

## 10.3 `ListObjectsV2`

行为：

- 调用百度目录列表接口
- 映射前缀、分隔符、分页游标

设计取舍：

- `ContinuationToken` 使用网关自定义编码
- 首版只保证常见 SDK 分页工作正常

## 10.4 `HeadObject`

行为：

- 调用百度元信息查询
- 返回对象长度、修改时间、ETag
- `Last-Modified` 直接使用百度对象的服务端修改时间
- 网关不持久化 `x-amz-meta-mtime` 这类对象自定义元数据；对需要避免额外
  modtime 元数据读取或希望显式采用服务端时间语义的客户端（如 rclone），可
  配置 `use_server_modtime`

## 10.5 `GetObject`

行为：

- 调用百度 `filemetas + dlink`
- 本地网关流式转发响应体
- 支持 `Range`
- 与 `HeadObject` 保持一致，返回百度对象自身的 `Last-Modified`

## 10.6 `PutObject`

行为：

- 接收对象体
- 进入 `AdaptiveBuffer`
- 计算百度分片 MD5 列表
- 调用百度 `precreate`
- 逐块上传
- 调用百度 `create`
- 忽略 `x-amz-meta-mtime` 这类对象自定义元数据，保持网关本地无状态；对象
  修改时间语义回落为百度服务端时间（通常接近上传完成时间）

## 10.7 `DeleteObject`

行为：

- 调用百度删除接口

## 10.8 Multipart

支持：

- `CreateMultipartUpload`
- `UploadPart`
- `CompleteMultipartUpload`
- `AbortMultipartUpload`

不支持：

- `UploadPartCopy`

## 11. 上传实现设计

## 11.1 总体策略

上传使用“三层策略”：

1. 小对象纯内存
2. 中对象内存优先 + 自动溢出
3. 大对象分片缓冲 + 双遍读取上传

核心原则：

- 尽量不产生最终完整临时文件
- 尽量不进行无意义的磁盘复制
- 在协议要求必须“先得到完整摘要列表”时，才允许使用可回读缓冲

## 11.2 `AdaptiveBuffer` 设计

推荐使用类似 `SpooledTemporaryFile` 的语义，但封装成自己的抽象，避免上层感知实现细节。

行为：

- 小于阈值时全部在内存中
- 超过阈值后自动溢出到本地 spool 文件
- 保证可重复读取
- 支持 `size()`、`rewind()`、`iter_chunks()`

推荐默认值：

- `memory_threshold_mb = 64`

说明：

- 这不是默认“先落盘”
- 而是默认“先走内存，必要时再溢出”

## 11.3 `PutObject` 详细流程

### 请求处理阶段

1. 校验 SigV4
2. 校验 Bucket 权限
3. 计算百度目标路径
4. 读取请求体写入 `AdaptiveBuffer`
5. 同时累计对象总大小

### 百度摘要阶段

1. `rewind()`
2. 按百度分片大小切块
3. 计算所有 block md5
4. 生成 `block_list`

### 百度上传阶段

1. 调用 `precreate(path, size, block_list)`
2. `rewind()`
3. 再次按百度分片大小读取
4. 顺序调用 `upload_slice`
5. 调用 `create_file`

### 收尾阶段

1. 关闭并清理缓冲
2. 返回 S3 兼容响应

## 11.4 为什么 `PutObject` 不能保证绝对 one-pass

原因不是实现偷懒，而是百度协议要求：

- `precreate` 先要完整 `block_list`
- `block_list` 又依赖完整对象内容

因此：

- 若对象体不能完整回读，就无法在通用场景中上传

最终结论：

- **小对象可以做到纯内存**
- **大对象只能做到“内存优先 + 可回读缓冲”**

## 12. Multipart 实现设计

## 12.1 对外语义

网关对客户端暴露标准 S3 Multipart 语义。

## 12.2 对内语义

网关不直接把 S3 part 机械映射成百度分片。

而是：

- S3 Multipart 是外部协议
- 百度分片上传是内部协议
- 两者由网关做适配转换

## 12.3 `UploadPart` 处理

每个 part：

1. 校验会话有效性
2. 读取 part 到 `AdaptiveBuffer`
3. 计算 part ETag
4. 记录 part 元数据
5. 暂不立即向百度提交最终对象

说明：

- 这里可以只缓冲 part，而不合成完整对象临时文件
- 这比“Complete 时先拼成一个超大临时文件”更省磁盘

## 12.4 `CompleteMultipartUpload` 处理

处理流程：

1. 读取所有 part，按 `part_number` 排序
2. 构造“逻辑连续流”
3. 第一遍遍历：
   - 按百度分片大小切块
   - 计算完整对象的 `block_list`
4. 调用百度 `precreate`
5. 第二遍遍历：
   - 重新顺序读取各 part
   - 按百度分片大小聚合并上传
6. 调用百度 `create`
7. 清理所有 part 缓冲和会话状态

关键点：

- 不生成完整合并文件
- 但允许多次顺序读取各 part

## 12.5 `AbortMultipartUpload`

行为：

- 清理相关缓冲
- 直接移除进程内会话

## 12.6 过期回收

网关运行中按需执行：

- 清理过期 multipart 会话
- 关闭并删除过期会话占用的 spool 缓冲

## 13. 对 `bdm_baidu` 的改造建议

当前 `BaiduUploadApi` 主要面向本地文件路径。

建议新增以下能力：

### 13.1 面向流的摘要计算

新增：

- `iter_block_md5s(source, block_size)`
- `collect_block_md5s(source, block_size) -> list[str]`

### 13.2 面向流的上传

新增：

- `upload_stream(source, remote_path, size, ...)`
- `upload_blocks(remote_path, size, block_md5s, blocks_iter, ...)`

### 13.3 上传输入抽象

约定统一输入协议：

- 支持 `read(size)` 的二进制流
- 支持 `seek(0)` 回到开头
- 支持顺序迭代 block

这样可同时支持：

- 本地文件
- 内存缓冲
- spool 缓冲
- multipart 逻辑流

## 14. 错误处理设计

## 14.1 错误分类

- S3 协议错误
- 本地状态错误
- CLI 登录态错误
- 百度上游错误
- 资源限制错误

## 14.2 返回原则

对客户端：

- 优先返回标准 S3 XML 错误

示例映射：

- Bucket 不存在 -> `NoSuchBucket`
- Object 不存在 -> `NoSuchKey`
- 鉴权失败 -> `SignatureDoesNotMatch` / `InvalidAccessKeyId`
- 上游不可用 -> `InternalError` 或 `ServiceUnavailable`

## 14.3 本地日志

日志要求：

- 不记录百度 Access Token
- 不记录 S3 `secret_key`
- 不记录完整 Authorization 头
- 请求日志保留 `request_id`、bucket、key、状态码、耗时

## 15. 性能与资源控制

## 15.1 并发控制

建议限制：

- 全局最大并发请求数
- 最大同时上传数
- 单请求最大内存占用

## 15.2 默认资源参数

建议默认：

- `host = 127.0.0.1`
- `port = 19141`
- `memory_threshold_mb = 64`
- `max_concurrency = 4`
- `multipart_expire_hours = 24`

## 15.3 背压策略

当资源不足时：

- 新请求尽早失败
- 正在进行的上传不被强杀
- 返回明确错误，提示降低并发或调大阈值

## 16. 用户如何使用

## 16.1 使用前提

用户需要先完成现有系统的标准接入流程：

1. 部署 `bdm-web`
2. 在 Web 管理端绑定百度账号
3. 在设备页创建一个 CLI 设备，获得 API Key
4. 在 Web 的 S3 管理页面创建 Bucket
5. 在 Web 的 S3 管理页面创建 S3 凭据
6. 在本机执行 `bdm-cli login`

也就是说，S3 网关不是独立产品，而是建立在现有 CLI 登录态之上的本地能力。

## 16.2 首次初始化流程

### 第一步：登录 CLI

```bash
uv run bdm-cli login --server https://your-bdm.example.com --api-key <API_KEY>
uv run bdm-cli auth status
```

结果：

- 本地保存 API Key
- 首次拉取百度 Token
- 记录授权目录与百度账号信息

### 第二步：在 Web 创建 Bucket 与 S3 凭据

管理员在 `bdm-web` 中完成：

- 创建 Bucket `backups`
- 设置其百度目录映射
- 创建一组 S3 AK/SK
- 绑定该凭据可访问的 Bucket

创建后，Web 页面会展示：

- Bucket 名
- 映射目录
- `access_key`
- `secret_key`

注意：

- `secret_key` 只显示一次

### 第三步：查看 S3 配置状态

```bash
uv run bdm-cli s3 status
```

说明：

- 该命令会实时从 `bdm-web` 查询 Bucket 与 S3 凭据摘要
- 不依赖本地同步缓存

### 第四步：启动本地网关

```bash
uv run bdm-cli s3 serve --host 127.0.0.1 --port 19141
```

启动成功后，本地网关开始监听。

## 16.3 使用 AWS CLI 验证

```bash
AWS_ACCESS_KEY_ID=<access_key> \
AWS_SECRET_ACCESS_KEY=<secret_key> \
aws --endpoint-url http://127.0.0.1:19141 s3 ls
```

查看对象：

```bash
AWS_ACCESS_KEY_ID=<access_key> \
AWS_SECRET_ACCESS_KEY=<secret_key> \
aws --endpoint-url http://127.0.0.1:19141 s3 ls s3://backups
```

上传文件：

```bash
AWS_ACCESS_KEY_ID=<access_key> \
AWS_SECRET_ACCESS_KEY=<secret_key> \
aws --endpoint-url http://127.0.0.1:19141 s3 cp ./demo.txt s3://backups/demo.txt
```

下载文件：

```bash
AWS_ACCESS_KEY_ID=<access_key> \
AWS_SECRET_ACCESS_KEY=<secret_key> \
aws --endpoint-url http://127.0.0.1:19141 s3 cp s3://backups/demo.txt ./demo.txt
```

## 16.4 使用 rclone

配置示例：

```text
[bdm-local]
type = s3
provider = Other
access_key_id = <access_key>
secret_access_key = <secret_key>
endpoint = http://127.0.0.1:19141
region = us-east-1
force_path_style = true
use_server_modtime = true
```

列目录：

```bash
rclone ls bdm-local:backups
```

同步目录：

```bash
rclone sync ./data bdm-local:backups/data
```

说明：

- 推荐开启 `use_server_modtime = true`，显式采用百度服务端时间语义。
- 当前网关不会保存对象自定义 `x-amz-meta-mtime`；`Last-Modified` 返回的是百度对象服务端时间，而不是源文件原始修改时间。

## 16.5 使用 restic

初始化仓库：

```bash
export AWS_ACCESS_KEY_ID=<access_key>
export AWS_SECRET_ACCESS_KEY=<secret_key>
export RESTIC_REPOSITORY="s3:http://127.0.0.1:19141/backups/restic-repo"
export RESTIC_PASSWORD="<restic-password>"

restic init
```

备份：

```bash
restic backup /path/to/data
```

## 16.6 日常使用流程

日常使用时，用户通常只需要：

1. 保证 `bdm-cli` 已登录
2. 启动 `bdm-cli s3 serve`
3. 让本机 S3 客户端指向本地 endpoint

实际运行过程：

1. S3 客户端发请求到本地网关
2. 网关校验本地 S3 AK/SK
3. 网关根据 bucket 定位百度路径
4. 网关检查本地百度 Token 是否有效
5. 网关实时向 `bdm-web` 请求当前 Bucket 与 S3 凭据上下文
6. 若 Token 即将过期，自动向 `bdm-web` 刷新
7. 网关直连百度完成读写
8. 将结果返回给客户端

对用户来说，体验上就是：

- “本机多了一个 S3 endpoint”
- 后面继续用 AWS CLI / rclone / restic 即可

## 16.7 重启后的行为

网关重启后：

- CLI 登录态仍在
- 未完成的 multipart 会话直接丢失，客户端需重新发起上传
- 不存在需要恢复的本地 S3 网关持久化状态

因此用户不需要每次都重新配置，只要重新启动：

```bash
uv run bdm-cli s3 serve
```

## 16.8 长期运行方式

长期使用建议把本地网关托管为系统服务。

在 macOS 上，推荐使用 `launchd` 托管：

- 启动命令：`uvx bdm-cli s3 serve --host 127.0.0.1 --port 19141`
- 配合用户级 LaunchAgent 常驻运行

## 17. 端到端完整使用流程

下面是一条从零到可用的完整链路。

### 阶段 A：管理员准备控制面

1. 部署 `bdm-web`
2. 配置百度开放平台应用
3. 在 Web 页面完成百度账号授权
4. 在设备页创建 CLI 设备并发放 API Key
5. 在 Web 页面创建 Bucket 与 S3 凭据

### 阶段 B：本机准备 CLI 登录态

1. 安装 `bdm-cli`
2. 执行 `bdm-cli login`
3. 执行 `bdm-cli auth status` 确认状态正常

### 阶段 C：初始化本地 S3 网关

1. 确认 Web 中已存在所需 Bucket 与 S3 凭据
2. 启动 `bdm-cli s3 serve`

### 阶段 D：业务工具接入

1. 在 `aws cli` / `rclone` / `restic` 中配置：
   - endpoint
   - access_key
   - secret_key
2. 指向本地 bucket 开始读写

### 阶段 E：运行期自动处理

1. Token 到期前自动刷新
2. 百度对象路径自动映射
3. 上传时走“内存优先 + 受控溢出”
4. Multipart 会话按本地状态表管理

### 阶段 F：异常恢复

1. 若本地网关退出，重启 `bdm-cli s3 serve`
2. 若百度授权失效，在 Web 重新授权
3. 若 S3 凭据泄漏，在 `bdm-web` 吊销该凭据，后续请求立即失效

## 18. 实施顺序建议

## 阶段 1：最小可用

- `bdm-cli s3 serve`
- `bdm-web` S3 管理页面
- `GET /api/v1/cli/s3/resources`
- `POST /api/v1/cli/s3/auth-context`
- SigV4
- `ListBuckets`
- `HeadBucket` / `CreateBucket`
- `ListObjectsV2`
- `HeadObject`
- `GetObject`
- `PutObject`
- `DeleteObject`

## 阶段 2：Multipart

- `CreateMultipartUpload`
- `UploadPart`
- `CompleteMultipartUpload`
- `AbortMultipartUpload`
- 过期回收
- spool 清理

## 阶段 3：兼容性与运维增强

- 更完整 XML 错误码
- 更完整 Header 兼容
- 客户端适配矩阵
- `launchd` 运行模板
- 指标与访问日志

## 19. 实施完成后的用户心智模型

功能完成后，用户对系统的理解应该非常简单：

1. `bdm-web` 负责发放登录能力和管理授权
2. `bdm-web` 也负责统一管理 Bucket 和 S3 凭据
3. `bdm-cli` 负责本机直连百度并实时调用控制面配置
4. `bdm-cli s3 serve` 只是把这条本机数据链路包装成一个 S3 endpoint

也就是：

- 控制面仍然是 `bdm-web`
- 数据面仍然是 `bdm-cli`
- S3 网关只是 `bdm-cli` 的另一种出口
