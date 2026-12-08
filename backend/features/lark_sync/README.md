# 飞书同步

负责将审核后的字段与值同步到飞书，并把设计部查询所需的审核数据制成快照。

主要代码：`syncer.py` 管业务同步，`design_snapshot.py` 管查询快照，`design_sync_trigger.py` 触发本机同步。飞书 API 适配器在 `backend/components/lark_client.py`；HTTP 入口在 `backend/api/sync.py` 和 `lark.py`。

重点测试：`backend/tests/test_color_sync.py`、`test_lark_client_records.py`、`test_design_sync.py`。设计部服务由 `compose.yaml` 启动，`backend/design_server.py` 仍是部署入口。

附件上传按顺序暂存到独立工作目录，以相对路径交给CLI，保留原文件名并避免同名文件覆盖。字段列表使用飞书原生接口的游标分页，逐页核对字段 ID 和总数；游标无效、重复、总数变化或缺项时拒绝继续，不用不完整字段清单写入。

参数图批量写回新增独立素材上传、多附件字段更新及批量核验方法，均使用CLI原生API入口与现有用户身份；普通参数值仍走原更新方法。素材token由业务任务保存，上传本身不绑定单元格。单张20MB以上及已有逐格进度保留原上传流程。
