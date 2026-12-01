# 阅读点身份服务

几个阅读点共用编号卡和数字键盘。工作人员在本站受理学员开户或补发申请，由另一位有权限的工作人员复核。复核员把一次领用码交给现场学员，学员在指定终端自己设置数字口令。之后学员用卡号和口令登录，系统给这台设备一个限时席位。学员退出或长时间不操作后，下一位才可登录。

## 启动

需要带 OpenSSL 的 Python 3.11 或以上版本和 SQLite 3.37 或以上版本。依赖来自 Python 标准库。数据库、密钥与备份请存放在受操作系统权限保护的目录。

```sh
python3 -m lessonpass --db ./lessons.sqlite --key ./service.pepper init --owner local-admin --name 值班运维
python3 -m lessonpass --db ./lessons.sqlite --key ./service.pepper serve --port 8080
python3 -m lessonpass.staff_tool --port 8080 --username local-admin
```

值班员控制台的 `help` 列出操作和请求字段。管理员先增设教学点和账号，分别赋予经办员 `clerk` 和复核员 `reviewer`，再部署设备。设备密钥仅在部署或轮换时返回。使用受限文件保存设备密钥，或由管理员到终端输入。

```sh
python3 -m lessonpass.kiosk --port 8080
```

终端以单人方式使用。数字口令输入不回显。卡号是十位数字，保留前导零，重名者各持自己的卡号。领用后终端回到登录菜单。工作人员控制台可确认席位是否占用，复核员确认上位学员离场后可结束该席位。交接时用查询返回的席位编号，重复请求不会退出继任学员。数据库结构版本 2 会在首次以新版本启动时原地补齐换机相关列和表；备份与恢复沿用同一结构。

## 操作流程

1. 管理员用 `sites/create`、`staff/create`、`staff/assign` 和 `terminals/provision` 准备教室。某位工作人员可以在不同点承担不同职责。管理员增设多点名册时可用 `roster/link` 关联已经确认的学员编号。
2. 复核员用 `roster/create` 报名，也可用 `intake/import` 批量登记，提交教学点及含 `reference`、`name` 的列表。同站相同来源编号和姓名可以重试。冲突批次原样退回，先向名册提供者确认权威记录。学员卡号和本站资格可以通过 `roster/list` 查询。
3. 经办员用 `permits/create` 提交学员编号、站点、指定终端和原因，首次设置选 `initial`，补发选 `recovery`。复核员在 `permits/list` 查待办，用 `permits/approve` 批准。取码输错卡号五次后申请会取消，代码丢失可取消原申请后重新办理。经办员可撤销本人申请，本站复核员可撤销本站申请。
4. 学员领用成功时新口令生效，原有席位立刻结束。仅提交和复核补发申请时，原席位可以继续使用。确知凭据遗失或需要立即保护时，复核员可用 `roster/hold` 暂停该凭据及其跨点席位，随后通过新的补发流程解除。停用教学点或一条名册资格只影响对应位置。
5. 教室要换设备时不要直接停用旧机，也不要只轮换密钥：换密钥仍算同一台物理设备。先部署新机，再由复核员用 `handoffs/plan` 提交旧、新终端编号和理由。新机立即标记为待交接，在 `handoffs/confirm` 生效前只接受自己的健康检查（`terminal/health` 或值班员转述的 `handoffs/health`），不能受理申请或登录席位。确认前仍用 `terminals/status` 查旧席位，用 `terminals/release` 提交同一个席位编号明确结束。`handoffs/confirm` 成功后旧机立即停用，旧设备回网也不能再登录或恢复原席位；重复确认返回已完成，不能让旧机重新加入。`handoffs/show` 和 `handoffs/list` 返回 `next_action`（`await_health`、`cancel_or_retry_health`、`end_seat`、`confirm`），`sites/workload` 汇总待交接场次。
   接管前已经领取成功的申请保留原结果；尚未领取但仍在有效期内的许可改绑到新机。尚未复核的申请仍要复核；已复核但没领取的申请由复核员对同一个申请编号重新 `permits/approve`，新码只在新机使用，到期时间沿用原审批，不会因换机延长。已取消、已超期或名册资格已经变化的申请不会在换机后重新出现。新机健康检查失败时交接停在待处理，可用 `handoffs/cancel` 取消并释放新机，旧机与旧席位不受影响。纯应急报失仍走 `terminals/retire` 的立即停用流程。通过 `sites/workload` 查看本站名册、待办数量和交接统计。复核员可查本站审计，管理员可查各站和全局事件。

申请待复核期限 30 分钟，复核后领用码有效 10 分钟。学员席位最多 40 分钟，连续空闲 4 分钟到期。工作人员会话有效 8 小时。管理员可按批次调用 `maintenance/sweep`，线上受理在每次核验时也会自行判断期限与当前权限。

## 本地接口

服务只绑定 IPv4 回环地址，使用 JSON POST 请求。路径为 `/v1/<操作>`，空请求传 `{}`。工作人员用 `Authorization: Bearer …`，设备用 `X-Terminal-Secret`，席位操作同时带设备头和 `X-Member-Session`。状态错误返回 `error.code` 与 `error.message`，凭据失败统一用 `identity_unavailable`。接口响应禁止缓存。跨主机部署需要独立受信任的加密接入层。读取资料只能通过当前已验证席位，前端须在退席时清除先前显示的信息。

对网络中断导致的未确认领用，先确认申请状态；若已领用，请用新口令登录。领取码和设备密钥不会再次返回。工作人员不得把口令、领用码或设备密钥写入申请原因、诊断日志或共享文件。审计按序号增量读取，同一次分页可沿用第一页的 `through` 以获得稳定的上限。

## 备份与恢复

在原库上运行 `backup --output ./snapshot.sqlite` 创建一致性备份，以 `--db ./snapshot.sqlite` 运行 `inspect` 检查。原密钥应另行备份。运行 `restore --output ./recovered.sqlite` 可将备份恢复到新文件，并设置新的管理员口令。恢复会隔离旧教学点、设备、工作人员口令、席位和未领用的申请，保存名册及历史。对照有效名册和人员授权后逐点启用，再设置工作人员的新口令、部署新终端和发放学员凭据。备份和恢复都拒绝覆盖已存在的文件。

## 本地检查

```sh
python3 -B -m unittest discover -s tests -v
python3 -m compileall -q lessonpass
PYTHONPATH=. python3 -B tests/acceptance.py
PYTHONPATH=.:tests python3 -B tests/acceptance_handoff.py
```

最后两条用临时数据库启动真正的本地服务、领取新凭据、在两站验证席位变化、结束席位并查询审计；第二条还实际办理一次换机、接管后的领用和复核员重新给码。夹具均为虚构。
