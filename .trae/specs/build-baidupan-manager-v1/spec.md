# 百度网盘个人管理服务与 CLI V1 Spec

## Why
当前仓库为空，但需求文档已经完整定义了一个“Web 控制面 + CLI 数据面”的个人百度网盘管理系统。我们需要先把这份大而全的需求收敛为一套可按阶段实施的 Python V1 规格，确保空仓起步时技术选型、功能边界和验收口径一致。

## What Changes
- 采用 Python 技术栈实现 V1：`FastAPI + Jinja2 + SQLAlchemy + SQLite` 构建 Web 管理服务，`Typer + Rich + httpx + keyring` 构建跨平台 CLI。
- 使用 `uv` 管理项目依赖、虚拟环境、锁文件和脚本入口。
- 定义单仓多包结构：`apps/web`、`apps/cli`、`packages/core`、`packages/baidu_sdk`。
- 实现管理员认证、百度 OAuth 目录授权、Token 加密存储、自动续期、CLI API Key 设备管理、Token 分发、审计日志和 Web 管理页面。
- 实现 CLI 登录、认证状态查询、百度账户信息、网盘容量、文件管理、上传下载、断点续传和 Token 轮换恢复。
- 将“设备撤销后旧百度 Token 是否立即失效”定义为必须先经真实环境验证的条件能力；未验证通过前，对外承诺降级为“阻止后续获取新 Token”。

## Impact
- Affected specs: 管理员认证、百度 OAuth、Token 生命周期、CLI 认证、设备管理、文件管理、上传下载、安全审计、部署发布
- Affected code: `pyproject.toml`、`uv.lock`、`apps/web/**`、`apps/cli/**`、`packages/core/**`、`packages/baidu_sdk/**`、`tests/**`、`Dockerfile`、`.env.example`

## ADDED Requirements
### Requirement: Python 项目基础与仓库结构
系统 SHALL 使用 `uv` 管理 Python 项目，并在单仓库中拆分 Web 服务、CLI 和共享核心模块。

#### Scenario: 初始化空仓工程
- **WHEN** 开始实现 V1
- **THEN** 仓库包含 `pyproject.toml`、`uv.lock` 和清晰的多包目录结构
- **AND** Web、CLI、共享领域模型与百度 API 封装彼此解耦
- **AND** 本地开发、测试、构建和运行命令可通过 `uv` 执行

### Requirement: Web 控制面
系统 SHALL 提供一个基于 FastAPI 的 Web 管理服务，负责管理员认证、百度授权、设备管理、Token 分发和审计能力，而不代理百度文件数据流。

#### Scenario: 管理员完成初始化和登录
- **WHEN** 部署后的首次初始化创建管理员账号
- **THEN** 系统不内置默认账号或默认密码
- **AND** 密码以 Argon2id 哈希保存
- **AND** 登录、退出、改密、会话失效和 CSRF 防护可用

#### Scenario: 管理员查看控制台首页
- **WHEN** 管理员访问首页
- **THEN** 页面展示百度账号授权状态、授权目录、Token 版本、最近续期结果和设备数量
- **AND** 页面不显示完整 Access Token、Refresh Token 或 App Secret

### Requirement: 百度 OAuth 与凭证生命周期
系统 SHALL 由 Web 服务独占保存百度 OAuth 应用配置和 Refresh Token，并安全完成目录授权、Code 兑换、凭证加密保存、自动续期和主动轮换。

#### Scenario: 完成目录授权回调
- **WHEN** 管理员发起百度目录授权并完成回调
- **THEN** 系统校验 `state`、授权会话和一次性 code 使用状态
- **AND** 服务端保存 access token、refresh token、scope、authorized paths、账号信息和 token_version
- **AND** 回调日志和代理日志中的敏感参数被脱敏

#### Scenario: Access Token 自动续期
- **WHEN** Access Token 接近过期或管理员主动触发轮换
- **THEN** 同一百度账号同一时刻最多只有一个刷新任务
- **AND** 刷新成功后原子更新 access token、refresh token 和过期时间
- **AND** 刷新失败时保留原有效凭证、记录告警并支持退避重试

### Requirement: CLI 设备与 API Key 管理
系统 SHALL 为每台 CLI 设备分配独立 API Key，并支持创建设备、轮换密钥、撤销设备、查看状态和访问审计。

#### Scenario: 创建设备 API Key
- **WHEN** 管理员在 Web 端创建设备
- **THEN** 系统生成高强度随机 API Key 并仅展示一次明文
- **AND** 服务端只保存 API Key 哈希和摘要
- **AND** 设备记录包含名称、系统信息、最近访问时间、最近访问 IP 和状态

#### Scenario: 撤销设备
- **WHEN** 管理员撤销某台设备
- **THEN** 该设备 API Key 立即失效且不能再获取新百度 Token
- **AND** 系统默认触发一次全局百度 Token 轮换
- **AND** 若百度旧 Token 立即失效能力未通过验证，产品行为与文案按降级边界执行

### Requirement: CLI 认证与本地凭证
系统 SHALL 提供一个基于 Typer 的跨平台 CLI，通过 Web 服务 API Key 获取百度 Access Token，并优先使用操作系统密钥管理设施保存本地敏感凭证。

#### Scenario: CLI 首次登录
- **WHEN** 用户执行 `bdm-cli login --server <url> --api-key <key>`
- **THEN** CLI 校验 Web 服务地址和 API Key
- **AND** 拉取设备状态、授权范围、授权目录和当前 token_version
- **AND** 将 API Key 与百度 Access Token 安全写入系统凭证存储

#### Scenario: CLI 检测到 Token 失效
- **WHEN** CLI 调用百度 API 返回明确的 Token 失效错误
- **THEN** CLI 自动向 Web 服务请求最新 Access Token
- **AND** 对可安全重试的请求做有限次数重试
- **AND** 对不可自动恢复的任务返回清晰错误和退出码

### Requirement: 百度文件 API 与命令面
系统 SHALL 提供直接调用百度开放平台的 CLI 文件管理命令，并统一封装请求、响应、错误处理、日志脱敏和 JSON 输出。

#### Scenario: 执行基础文件命令
- **WHEN** 用户执行 `whoami`、`quota`、`ls`、`tree`、`search`、`stat`、`mkdir`、`rm`、`mv`、`cp`、`rename`
- **THEN** CLI 直接与百度 API 通信
- **AND** 支持人类可读输出和纯 JSON 输出
- **AND** 退出码符合统一语义

### Requirement: 上传下载与断点续传
系统 SHALL 在 CLI 中实现百度文件上传、下载、进度展示、断点续传和任务恢复，而不将文件内容传回 Web 服务。

#### Scenario: 上传大文件并中断恢复
- **WHEN** 用户上传大文件且过程被中断
- **THEN** CLI 保存本地任务状态、uploadid、分片进度和文件校验信息
- **AND** 恢复时仅补传未完成分片
- **AND** 上传完成后返回最终文件信息

#### Scenario: 下载中断后恢复
- **WHEN** 用户下载文件过程中网络中断
- **THEN** CLI 使用本地临时文件和已下载字节数恢复任务
- **AND** 优先使用 HTTP Range
- **AND** 下载完成后校验大小和可用的 MD5 信息

### Requirement: 安全、日志与可观测性
系统 SHALL 在 Web 与 CLI 两侧统一落实敏感信息脱敏、审计日志、限流、健康检查和基础运行指标。

#### Scenario: 记录审计日志
- **WHEN** 发生管理员登录、百度授权、Token 刷新、API Key 操作、设备撤销、CLI 获取 Token 或系统异常
- **THEN** 系统记录时间、操作者、结果、错误码和 request_id
- **AND** 日志中不出现完整 Token、OAuth code、App Secret、完整下载链接或完整 `X-API-Key`

### Requirement: 分阶段交付与真实环境验证
系统 SHALL 按“技术可行性验证 -> Web MVP -> CLI 基础功能 -> 文件传输 -> 发布完善”的顺序推进，并在进入大规模实现前先完成百度关键能力验证。

#### Scenario: 验证旧 Token 失效能力
- **WHEN** 项目进入第一阶段可行性验证
- **THEN** 必须通过真实目录授权环境测试刷新前后两个 Access Token 的行为
- **AND** 只有验证通过后，V1 才能对外承诺“撤销后旧 Token 立即失效”
- **AND** 若验证不成立，则后续实现、界面文案和验收边界统一降级

## MODIFIED Requirements
无。

## REMOVED Requirements
无。
