# Knowledge Provider 内部接口

2026-09-13 源码解耦；默认仍为 RAGFlow，不代表已接 WeKnora 或已部署。

## 分工

- `application/ports/knowledge_provider.py`：数据面 Port、类型化 dataset/document/chunk、
  解析状态和异常。Port 不拥有数据库事务，不提供 dataset 创建、删除或自动切换。
- `infrastructure/external/knowledge_provider.py`：配置与实现装配，仅允许当前 RAGFlow。
- `ragflow_provider.py`：HTTP 字段/数字状态/身份范围转换，底层沿用 `ragflow.py`。
- `infrastructure/repositories/reading_indexes.py` 从核准读法和有效加工依据建立索引单，按版本、用途、原始摘要核对就绪状态。
- `infrastructure/messaging/provider_delivery.py` 按原上传标识、解析请求及回执恢复进度，`index_delivery.py` 负责代次、工作租约与同事务交回结果。
- `infrastructure/external/web_index.py` 只访问预建的网页业务索引。API 能读，索引任务能读和新建文档，先核索引 UUID。

## 适配器的义务

精确查找必须拒绝截断结果；远端文档需核对 ID、dataset、文件名和实际原文字节哈希。
上传/解析不擅自重试，结果未知交回应用层对账；无确认回执不能假定操作从未发生。
解析状态归一为 `ParseStatus`，无法识别时为 UNKNOWN 并阻断，不当成功或永远轮询。
检索结果规范化后仍须由 Knowledge 按受权完整 binding 和 tenant 过滤，再生成领域引用。
HTTP 超时/协议/不可用继承统一错误；取消透传，所有调用路径释放客户端。
诊断 metadata 不参与授权和状态判定；非有限检索分数归零，不进入有效相关度。

## 权限与恢复

网页和证据索引单各自记载目标绑定、执行代次和发布结果。外部结果未知时只查原请求，目标变更时不得沿用旧回执。检索前按本次授权筛出版本和文档编号，结果回到 PostgreSQL 原文定位后再验权。索引本身不授予任何资料使用权。

## 验证

`tests/test_knowledge_provider.py` 守住适配、异常、资源关闭和禁止业务重新依赖
RAGFlow 客户端的结构边界；`tests/test_provider_port_db.py` 用非 RAGFlow 假实现
运行真实回执/Inbox，验证重放、未知上传恢复与 scope 变化拒绝。
网页全文和证据检索分别使用正式索引服务复验，隔离样本与未验证范围见 D09 总账。
