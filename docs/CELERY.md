# Knowbase Backend 异步任务与运行角色

`knowbase-backend` 的 API、Worker、Scheduler、Migration 来自同一源码和不可变镜像，分别通过 `app.bootstrap.api`、`app.bootstrap.worker`、`app.bootstrap.scheduler`、`app.bootstrap.migration` 启动。

正文读法核准时，业务事务同时提交索引单与发件箱。Scheduler 定时交由 Worker 检查缺项、发布和对账。Worker 在 `knowledge.ingest.v1` 按索引单、执行代次和步骤处理，提交前复核授权与租约，完成后写 Inbox。

网页查询和后台写入各有独立身份。调度进程只持绑定信息，不持两类索引的调用密钥。回包丢失先查原号。故障领办和回退见[索引投递与回执](durable-delivery-luna.md)。

新 K8s 资源由 `tpl-app/k8s-scaffold-v2` 的统一运行角色模型生成。旧 `celeryworker-knowbase-admin-backend` 与 `nodebullworker-knowbase-web-backend` 只属于 v1 回滚拓扑，在 R5/R7 门禁前保留，但不得作为新源码或新部署生成器。
