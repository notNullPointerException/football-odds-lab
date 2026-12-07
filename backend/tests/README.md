# 测试

## 1. 单元 / 功能 / HTTP 冒烟（Python unittest）

cwd = `backend`：

```bash
.venv/bin/python -m unittest discover -s tests -v
```

| 文件 | 类型 | 依赖 |
| --- | --- | --- |
| `test_unit_jc_history.py` | 纯函数单测（比分→赛果、字段归一化、筛选条件、市场去水/模型头对错） | 无 |
| `test_unit_pick_service.py` | 纯函数单测（赔率分档、Wilson 区间、精选排序） | 无 |
| `test_unit_friendly_errors.py` | 用户侧错误话术（LLM 402/429/超时映射、全局 500/404/422 兜底不泄露内部细节、维护页） | 无 |
| `test_unit_email_reset.py` | 邮箱验证码规范化/哈希/次数/用途隔离 | 无 |
| `test_functional_services.py` | 历史库分页/筛选/汇总、市场热门统计、模型覆盖/只看模型、分档统计缓存 | 本地 MySQL |
| `test_functional_email_reset.py` | 邮箱验证码发码/验码/重置/换绑流程（不真实发外部邮件） | 本地 MySQL + Redis |
| `test_functional_cs_guest.py` | 未登录访客客服：影子账号/会话复用/管理端回复/访客隔离 | 本地 MySQL + Redis |
| `test_functional_jc_match.py` | 批量 fixture 解析 == 逐场解析、预加载候选等价 | 本地 MySQL + 本地服务 |
| `test_functional_indexes.py` | 2026-12 查询优化索引仍在 | 本地 MySQL |
| `test_api_smoke.py` | 只读 HTTP 冒烟（含精选契约、历史接口、静态页） | 本地服务 8000 |

- `test_api_smoke` / `test_functional_jc_match` 在 8000 未启动或没有在售赛事时自动 skip。
- 全部只读，不写库、不触发预测、不碰 `master`/线上。

## 2. 浏览器 UI 冒烟（headless Chrome + CDP）

先确保 uvicorn 127.0.0.1:8000 已启动，然后：

```bash
.venv/bin/python tests/ui/ui_jch_history.py   # 竞彩/胜负14场历史（卡片+市场/模型块）：39 项
.venv/bin/python tests/ui/ui_jc_picks.py      # 高命中精选 + 菜单/客服图标：14 项
.venv/bin/python tests/ui/ui_cs_chat.py       # 会员客服窗：15 项
.venv/bin/python tests/ui/ui_login_guest.py   # 登录页验证码转圈/注册布局/访客客服：16 项
```

脚本启动独立 Chrome profile（端口 9334/9335/9337/9338），不读用户浏览器数据。
截图输出到 `/tmp/jch-*.png`、`/tmp/jc-picks-*.png`。

## 3. 与线上隔离

这些测试只访问 `127.0.0.1:8000` 和本地库（`test` 分支环境）。
不要把它们改成 `zq168ai.com`，也不要在香港服务器上跑会写库的探针。
