# 基于 baidupan-manager 封装 S3 兼容接口的技术方案草案

## 1. 目标

在现有 `baidupan-manager` 项目基础上，增加一个可被常见 S3 客户端接入的兼容接口层，使外部工具能够通过近似 S3 的方式访问百度网盘已授权目录。

本方案的目标不是完整复刻 AWS S3，而是提供一个**有限子集、单租户、单账号**的 S3 兼容网关，优先满足：

- 挂载类客户端接入
- 备份类工具接入
- 通过统一的对象存储协议复用现有生态工具

## 2. 结论

### 2.1 可行性结论

结论：**可行，但应按“有限兼容”实施，不宜承诺完整 S3。**

现有项目已经具备以下复用基础：

- 百度文件管理能力：目录列表、详情、创建目录、删除、移动、复制、重命名
- 百度上传能力：预上传、分片上传、创建文件
- 百度下载能力：解析下载地址、断点续传、完整性校验
- 服务端凭证管理能力：加密存储、自动续期、授权目录边界、设备鉴权、审计日志

当前最大的新增工作不在百度 SDK，而在：

- S3 协议兼容层
- S3 鉴权签名处理
- XML 响应格式
- 本地网关数据流调度
- Multipart Upload 会话与分片状态管理
- Web 控制面上的 Bucket 与 S3 凭据管理

### 2.2 推荐实施结论

建议将 S3 兼容网关实现为一个独立模块，并优先通过 `bdm-cli` 新增子命令来启动本地网关，例如：

- `bdm-cli s3 serve`

原因：

- 当前项目本身已经有 CLI 数据面，并且 CLI 侧可直接访问百度网盘
- 若 S3 网关与客户端部署在同一主机上，可以直接复用本机网络直连百度，避免经过 Web 服务中转文件内容
- 通过 `bdm-cli` 启动本地网关，更符合“控制面发 Token，本地进程跑数据面”的既有架构
- Bucket 与 S3 凭据统一放在 `bdm-web` 管理，更符合控制面职责
- 独立模块仍然保留清晰边界，避免把 S3 协议逻辑塞进 `apps/web`

## 3. 与当前项目的匹配度

### 3.1 可直接复用的能力

1. `packages/baidu_sdk`
   - 可复用百度网盘文件、上传、下载核心能力
2. `packages/core`
   - 可复用配置、错误码、日志脱敏、加密能力
3. `apps/web` 的数据库模型与服务层
   - 可复用百度账号、凭证、授权目录、Token 刷新逻辑

### 3.2 当前架构的限制

现有项目是典型的“控制面 + CLI 数据面”结构：

- Web 端负责授权、续期、设备管理
- CLI 端直连百度，不经过服务端传输文件内容

若 S3 网关以本地 CLI 子命令方式运行：

- Web 端仍只负责控制面
- S3 客户端与本地网关通信
- 本地网关直接访问百度网盘
- 上传下载数据不经过远端 Web 服务中转

这意味着该方案与当前架构是相容的，主要变化集中在本机部署模型、S3 协议适配和本地资源管理，而不是远端服务带宽模型。

## 4. 兼容范围建议

## 4.1 首版建议支持的 API

首版建议仅支持以下高价值接口：

- `ListBuckets`
- `HeadBucket`
- `ListObjectsV2`
- `HeadObject`
- `GetObject`
- `PutObject`
- `DeleteObject`
- `CreateMultipartUpload`
- `UploadPart`
- `CompleteMultipartUpload`
- `AbortMultipartUpload`

### 4.2 首版建议明确不支持的能力

首版不建议支持以下能力：

- IAM
- STS
- Bucket Policy
- ACL
- Presigned URL / Presigned POST
- Versioning
- Object Lock
- SSE-KMS
- Lifecycle
- Event Notification
- SelectObjectContent
- CopyObject 的完整 S3 语义

### 4.3 兼容口径建议

对外表述建议使用：

`S3-compatible subset`

不建议使用：

- “完整 S3 兼容”
- “可替代 AWS S3”
- “与 MinIO / Ceph RGW 完全兼容”

## 5. 核心映射设计

### 5.1 Bucket 与百度目录的映射

建议采用最简单、最稳定的模型：

- 一个 S3 Bucket 对应一个固定的百度目录前缀
- 统一映射到：`/apps/<app name>/oss/buckets/<bucket name>`
- Bucket 不是动态扫描出来的，而是在本系统内显式配置

其中：

- `app name` 指百度网盘开放平台中的应用 `App Name`
- 不是本项目仓库名、Python 包名或服务名

推荐映射：

- `bucket.name = backups`
- `bucket.root_path = /apps/<百度网盘 App Name>/oss/buckets/backups`

对象 Key 映射为：

- 对象 Key 映射为：

- `s3://backups/a/b/c.txt`
- 百度路径：`/apps/<百度网盘 App Name>/oss/buckets/backups/a/b/c.txt`

对当前项目，应以百度网盘应用配置中的 `App Name` 为准。若百度侧 `App Name`
就是 `baidupan-manager`，则实际路径形如：

- `bucket.root_path = /apps/baidupan-manager/oss/buckets/backups`
- `s3://backups/a/b/c.txt` -> `/apps/baidupan-manager/oss/buckets/backups/a/b/c.txt`

### 5.2 为什么不建议把整个网盘直接映射成一个 Bucket

不建议直接把整个授权空间暴露成单个超大 Bucket，原因是：

- 权限边界不够清晰
- 不利于后续多目录、多用途隔离
- 后续做配额、审计、限流和问题排查会比较困难

同时，统一挂载到 `/apps/<百度网盘 App Name>/oss/buckets/` 前缀还有额外好处：

- 目录用途清晰，便于与其他业务目录隔离
- 后续迁移、备份和排障时更容易定位对象存储数据
- 更符合“应用私有目录下按能力分区”的组织方式

### 5.3 对象元数据映射

建议映射规则如下：

- `Key` -> 百度完整相对路径
- `Size` -> 百度 `size`
- `LastModified` -> 百度 `mtime`
- `ETag` -> 优先使用百度返回的 `md5`

但需要注意：

- 百度返回的 `md5` 并不总是合法 32 位十六进制
- Multipart 文件的 ETag 不应承诺与 AWS S3 完全一致

因此文档中应明确：

- `ETag` 仅作为兼容性输出字段，不保证与 AWS S3 语义完全一致

## 6. 鉴权方案建议

### 6.1 外部鉴权

如果目标是兼容通用 S3 客户端，建议首版支持：

- AWS Signature V4

这是兼容性的基础，否则很多现成客户端无法直接接入。

### 6.2 内部鉴权数据模型

建议新增独立的 S3 访问凭证模型，例如：

- `S3AccessKey`
- `S3SecretKey`
- `bucket_permissions`
- `status`
- `last_used_at`
- `last_used_ip`

不建议复用现有 CLI API Key，原因是：

- CLI API Key 是自定义头认证，不是 S3 签名体系
- 协议职责不同
- 后续审计、吊销、限流粒度也不同

### 6.3 服务端到百度的鉴权

S3 网关内部仍复用现有百度凭证体系：

- 通过 CLI 现有凭证体系读取本地 API Key、Access Token 和授权目录
- Access Token 失效时，复用 CLI 现有刷新机制向 Web 控制面换取新 Token
- Bucket 与 S3 凭据配置由 Web 控制面统一下发到本地网关
- 所有百度访问仍受 `authorized_paths` 约束

## 7. 上传下载实现建议

### 7.1 下载

下载是首版里相对容易的一部分。

建议流程：

1. S3 网关解析对象 Key 对应的百度路径
2. 调用现有下载元信息解析能力拿到 `dlink`
3. 本地 S3 网关以流式方式读取百度响应
4. 将响应流透传给客户端
5. 对 `Range` 请求做兼容映射

注意点：

- 不能把整个文件读入内存
- 需要正确返回 `206 Partial Content`
- 需要正确处理 `Content-Length`、`Content-Range`

### 7.2 单对象上传 `PutObject`

首版建议采用**纯内存流式直传优先**方案，避免把整个对象先落到本地临时文件。

推荐流程：

1. 接收客户端上传流
2. 以百度分片大小为单位在内存中聚合分块
3. 边接收边计算分片摘要，并尽可能直接上传到百度分片接口
4. 所有分片完成后提交百度创建文件请求
5. 仅在协议约束无法满足时，才对单个对象或分片使用受控的本地兜底存储

这样做的优点：

- 更符合“网关与客户端同机部署”的使用场景
- 避免额外的本地磁盘读写和空间占用
- 上传数据链路更短，更贴近当前 CLI 直连百度的数据面设计

代价与约束：

- 需要改造现有 `BaiduUploadApi`，使其支持文件流或迭代器输入，而不再只依赖本地文件路径
- 百度预上传/创建流程依赖分片摘要，网关需要在流式接收过程中管理分片缓存与摘要计算
- 若客户端未提供 `Content-Length` 或发生重试乱序，部分场景实现复杂度会上升
- 因此仍建议保留“小范围、显式启用”的本地临时存储兜底能力，而不是完全禁止

### 7.3 Multipart Upload

这是首版最复杂的部分。

建议设计为网关自管会话，并优先采用“内存分片 + 状态持久化”的方式：

1. `CreateMultipartUpload`
   - 创建本地会话记录
   - 分配 `upload_id`
2. `UploadPart`
   - 每个 part 独立接收并处理
   - 优先在内存中完成分片聚合、摘要计算和上传
   - 记录 `part_number`、大小、摘要、百度侧上传状态
3. `CompleteMultipartUpload`
   - 汇总所有 part 的状态并完成百度侧提交
   - 清理会话状态
4. `AbortMultipartUpload`
   - 删除会话记录和未完成状态

首版仍不建议机械地把 S3 的每个 part 一一映射为百度上传分片，原因是：

- 百度分片协议与 S3 Multipart 协议不是同一语义层
- 直接一一映射会让异常恢复和校验逻辑非常复杂
- 会显著增加会话一致性处理成本

更合适的方式是：

- S3 Multipart 作为网关对外协议
- 百度分片上传作为网关对内协议
- 由网关负责做两种分片语义之间的转换

## 8. 元数据与数据库建议

建议新增以下模型。

其中：

- 主数据建议放在 `bdm-web` 数据库
- 本地网关仅保存运行态数据，不持久化缓存 S3 配置

### 8.1 Bucket 配置

- `S3Bucket`
  - `id`
  - `name`
  - `root_path`
  - `bucket_path_template`
  - `enabled`
  - `created_at`
  - `updated_at`

### 8.2 访问凭证

- `S3Credential`
  - `id`
  - `access_key`
  - `secret_key_hash`
  - `status`
  - `permissions`
  - `created_at`
  - `expires_at`
  - `last_used_at`
  - `last_used_ip`

### 8.3 Multipart 会话

- `S3MultipartUpload`
  - `id`
  - `upload_id`
  - `bucket_id`
  - `object_key`
  - `target_path`
  - `status`
  - `created_at`
  - `expires_at`

### 8.4 Multipart 分片

- `S3MultipartPart`
  - `id`
  - `upload_id`
  - `part_number`
  - `etag`
  - `size`
  - `baidu_part_state`
  - `created_at`

## 9. 风险评估

### 9.1 高风险

1. 协议兼容性风险
   - 不同 S3 客户端对 XML、错误码、Header、签名实现细节较敏感
2. 流式上传实现复杂度
   - 需要在不依赖完整临时文件的前提下完成分片摘要、状态管理和异常恢复
3. Multipart 实现复杂度
   - 会话一致性、分片映射、异常恢复都需要认真设计

### 9.2 中风险

1. ETag 语义偏差
   - 百度 MD5 不完全稳定
2. 大目录分页兼容
   - `ListObjectsV2` 的 `ContinuationToken` 需要自定义实现
3. 下载重定向与 Range 行为差异
   - 需要实测百度返回行为
4. 本地资源控制
   - 长连接、高并发上传时需要限制内存占用和并发数

### 9.3 低风险

1. Bucket 到目录映射
2. 基础对象删除
3. 基础对象 HEAD/GET

## 10. 实施路径建议

### 阶段 1：最小可用版本

目标：尽快打通一个可由本机 S3 客户端接入的只读/轻写版本。

范围：

- `bdm-cli s3 serve`
- Bucket 配置
- SigV4 鉴权
- `ListBuckets`
- `ListObjectsV2`
- `HeadObject`
- `GetObject`
- `PutObject`
- `DeleteObject`

### 阶段 2：补齐 Multipart

范围：

- `CreateMultipartUpload`
- `UploadPart`
- `CompleteMultipartUpload`
- `AbortMultipartUpload`
- Multipart 会话过期回收
- 小范围本地兜底缓存清理机制

### 阶段 3：兼容性增强

范围：

- 更完整的错误码和 XML 输出
- 更严格的 Header 兼容
- 常见客户端适配测试
- 性能优化和限流策略

## 11. 代码组织建议

建议新增：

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
          models.py
          routers/
            buckets.py
            objects.py
            multipart.py
          services/
            bucket_service.py
            control_plane.py
            object_service.py
            multipart_service.py
            xml_response.py
```

复用：

- `bdm_core`
- `bdm_baidu`
- `bdm_cli` 现有本地凭据、Token 刷新与百度会话能力
- `bdm-web` 新增的 S3 实时调用接口

建议避免：

- 在 `apps/web` 中混入大量 S3 专用协议逻辑
- 为首版上传流程强制引入“大对象必须先完整落盘”的实现前提

## 12. 推荐决策

如果你的目标是：

- 让备份工具、挂载工具、同步工具通过 S3 协议接入百度网盘

那么建议继续推进，按以下原则实施：

- 只做有限 S3 子集
- Bucket 与 S3 凭据统一在 `bdm-web` 管理
- 由 `bdm-cli` 提供 `s3 serve` 子命令启动本地 S3 网关
- 由网关在请求时实时调用 Web 获取 S3 配置上下文
- 上传下载数据从本机直连百度，不经过远端 Web 服务中转
- 首版按“纯内存流式直传优先，小范围本地兜底缓存补位”的原则实现
- Bucket 统一映射到 `/apps/<百度网盘 App Name>/oss/buckets/<bucket name>`
- 单账号、单租户先跑通，再考虑扩展

如果你的目标是：

- 对外宣称完整替代 S3 服务

那么当前项目基础并不适合直接承诺这个目标，成本和兼容性压力都会明显上升。

## 13. 下一步建议

建议下一步直接进入技术设计细化，输出以下三份内容：

1. 接口清单与兼容边界
2. 数据库表结构草案
3. 分阶段开发任务拆解

如果按这个方向继续，下一版文档建议直接写成可开发的实施设计，而不是继续停留在可行性讨论层。
