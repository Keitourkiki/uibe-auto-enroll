# UIBE 成长惠园自动报名工具

面向对外经济贸易大学成长惠园（https://ea.uibe.edu.cn）的课程自动监控、到点抢报与手机通知工具。

> **⚠️ 免责声明**
>
> - 本项目仅供个人**技术学习与研究交流**使用，不构成任何形式的官方工具或商业服务。
> - **禁止**利用本项目对学校教务系统、成长惠园平台及相关接口发起高频恶意请求、压力测试或任何影响系统正常运行的自动化滥用行为，使用时请保持合理的请求间隔。
> - 因违反学校规章制度、平台使用条款或相关法律法规所产生的一切后果与风险（包括但不限于账号受限、报名失效等），均由**使用者自行承担**，项目作者不承担任何直接或连带责任。

- **零第三方依赖**：纯 Python 标准库实现，装好 Python 3.10+ 即可直接运行，无需 `pip install`。
- **智能防冲突与学分止损**：支持导入教务系统 Word 课表（`.docx`）、临时调课、外部 `.ics` 日历；各平台学分修满后自动停止对应类别报名。
- **可控的审批机制**：非空闲时段、超时长或跨天活动先转“待审批”，确认后才报名，避免误报。
- **安全不存明文密码**：账号密码与邮箱授权码存入 Windows 凭据管理器或通过环境变量传入，不写入配置文件。
- **自带本地网页配置台**：浏览器打开本地页面即可可视化导入课表、调整选课规则与临时屏蔽时段。

---

## 快速开始（Windows）

### 1. 环境准备
确保电脑已安装 **Python 3.10 及以上版本**（终端运行 `python --version` 可确认），且处于**校园网**或可访问 `ea.uibe.edu.cn` 的网络环境。

### 2. 复制配置模板
在项目目录下打开 PowerShell，复制模板文件：

```powershell
Copy-Item config.example.yaml config.yaml
Copy-Item timetable.example.yaml timetable.yaml
```

打开 `config.yaml`，按注释填写最基础的三项：
1. `auth.username`：你的学号（也可用环境变量 `UIBE_USERNAME`）。
2. `me.college`：你的学院名称（如 `"金融学院"`，用于过滤限学院课程）。
3. `time_preferences`：**请务必按自己的空余时间修改**（模板里是示例时段）。落在这些时段内且不与课表冲突的课程会自动直接报名；其余空闲时段的课程会转入“待审批”。
4. `timetable.semester_start`：本学期第 1 周周一的日期（如 `2026-09-07`），用于按教学周判断课表冲突。

### 3. 导入课表
任选一种方式：
- **方式 A（推荐，网页配置台）**：运行 `python web_ui.py`，浏览器打开 `http://127.0.0.1:18500`，拖入教务系统导出的 `.docx` 课表，预览勾选后点击“确认覆盖导入”。
- **方式 B（命令行导入）**：
  ```powershell
  python main.py --import-timetable 学生课表.docx
  ```
- **方式 C（手动编辑）**：直接按格式修改 `timetable.yaml`。

### 4. 保存密码（不写进配置文件）
将统一身份认证密码存入 Windows 凭据管理器（如开启邮件通知，一并保存邮箱授权码）：

```powershell
python main.py --save-secret uibe_password
python main.py --save-secret smtp_password   # 可选：QQ 邮箱授权码，不是 QQ 密码
```

### 5. 试跑与正式启动
建议先用只读模式确认登录与筛选效果，再开启真实报名：

```powershell
python main.py --mock          # 离线假数据演练，熟悉输出格式
python main.py --list          # 联网拉取当前未结束课程，查看筛选与排序结果（不报名）
python main.py                 # 单次干跑（默认 dry_run: true，只打印不报名）
python main.py --loop --live   # 循环监控 + 临近开放时刻高频抢报（真实报名）
```

> 提示：如果登录遇到验证码拦截，可在浏览器登录成长惠园后复制 Cookie，在 PowerShell 中执行 `$env:UIBE_COOKIE = "PHPSESSID=..."` 后再运行。

---

## 本地网页配置台（推荐日常管理）

```powershell
python web_ui.py
```

启动后在浏览器访问 `http://127.0.0.1:18500`（仅本机可访问，可通过 `--port` 修改端口）。页面支持浅色/深色模式，提供四块常用功能：
- **临时调课**：快速添加某天某时段的临时占用（`block`）或临时停课释放（`free`），写入 `temp_overrides.yaml` 并立即生效；若与已报名讲座冲突会弹窗提示。
- **报名规则**：可视化开关与拖拽调整排序规则链、设置筛选条件、无课日策略与直接报名时段。
- **固定课表**：拖入 `.docx` 课表预览导入（可取消勾选不需要拦截的网课），也可在表格中手动增删改。
- **日程同步与通知**：配置外部 `.ics` 日历链接与邮件指令开关。

点击顶栏“保存”后，正在后台运行的程序会在 30 秒内热加载新配置，无需重启。
> 注意：通过网页保存会重写 `config.yaml`（不保留原有中文注释），需要查阅完整字段说明时可随时参考 `config.example.yaml`。

---

## 后台常驻与手机通知

### 配置手机通知
在 `config.yaml` 的 `notify` 中选择推送渠道（支持多选：`email`、`bark`、`serverchan`、`pushplus`），并用 `--save-secret` 存入对应密钥（`smtp_password` / `bark_key` / `serverchan_key` / `pushplus_token`），然后测试推送：

```powershell
python main.py --test-notify
```

报名成功/失败、新的待审批课程、审批即将过期、课后待评价提醒以及登录/网络异常都会推送到手机。

### 开机自启（Windows 任务计划程序）
配置好后可一键注册后台常驻运行（纯标准库实现，常驻内存仅约 15~20 MB，日志位于 `logs/enroll.log`）：

```powershell
python main.py --install-autostart    # 注册登录自启并立即后台启动
python main.py --uninstall-autostart  # 取消自启
```

---

## 选课与审批规则说明

所有时间均按北京时间（UTC+8）计算，核心逻辑如下：

1. **先修课程最高优先**：标题或所属平台含 `priority_keywords`（默认 `"先修课程"`）的课程优先处理，忽略常规同类型上限；若不在直接报名时段、与课表冲突或时长超过 `max_hours`（默认 3 小时），会转入待审批。当先修课程学分修满（0.4 分）后，自动按普通课程处理。
2. **严格时间防冲突**：综合检查固定课表（`timetable.yaml`）、临时规则（`temp_overrides.yaml`）、外部日历（`.ics`）以及已报名讲座，自动在讲座前后预留赶场缓冲（`buffer_minutes`，默认 15 分钟）。
3. **待审批队列**：不在直接报名时段、时长超限、跨天活动（如 MOOC/打卡）或命中 `confirm_keywords` 的课程不会擅自报名，而是登记到 `approvals.json` 等待确认：
   - 电脑端处理：`python main.py --review`（交互式逐门审批），或 `--pending` 查看后用 `--approve ID` / `--reject ID` 处理。
   - 手机端处理：在 `config.yaml` 中开启 `notify.email.reply_approval: true`，直接回复通知邮件即可同意或拒绝。
4. **排序与筛选**：默认排序链为 `先修 > 补缺平台 > 学分效率 > 院系/主题偏好 > 时段贴合 > 时间偏好优先级 > 学分 > 开始时间`，可在 `config.yaml` 或网页配置台中自由调整，并按需开启小班优先、线上讲座优先、每日/每周上限、关键词排除等规则。
5. **学分达标自动停止**：默认开启 `stop_when_enough: true`，当某平台（及其上级平台、选修学分）的“已修 + 进行中”学分已达标时，自动停止继续报该类课程；全部达标（志愿服务除外）后整体停止并发送通知。
6. **防重复报名**：已报名成功过的课程若被手动退课，程序会依据 `state.json` 跳过，不会再次自动抢报。
7. **课后评价提醒**：课程结束第 1 天与第 5 天若仍处于“待评价”状态，会发送提醒通知。

---

## 进阶功能

### 邮件指令（远程临时屏蔽 / 释放时段）
开启 `mail_listener.enabled: true` 并配置好邮箱通知后，用白名单邮箱给自己发送标题或正文为以下格式的邮件，程序会自动写入 `temp_overrides.yaml` 并回信确认（支持正文多行批量）：
- `屏蔽 12-05 09:00-11:00 面试`
- `释放 12-07 15:20-17:40 老师请假`

后台模式（`--daemon`）运行期间会自动轮询；若未开启后台，可单独运行 `python mail_listener.py`。

### 外部 `.ics` 日历同步
在 `config.yaml` 的 `schedule.ics_urls` 中填入日历订阅链接，即可将一次性日程（`VEVENT`）和带开始时间的待办（`VTODO`）纳入冲突检测（暂不支持每周重复事件）。若新增冲突影响到已报名未开讲的讲座，会自动发邮件告警。

---

## 常见问题

- **开着代理软件 / TUN 模式连不上学校网站？**
  程序默认会绕过系统代理直连校园网，不通再回退系统代理；如果开启了全局 TUN 虚拟网卡，请在代理软件中将 `uibe.edu.cn` 加入直连规则，然后运行 `python main.py --check-network` 诊断网络连通性。
- **如何把工具再分享给其他同学？**
  请只分享代码与 `*.example.yaml` 模板，**切勿打包**以下个人运行时文件（已在 `.gitignore` 中排除）：
  `config.yaml`、`timetable.yaml`、`temp_overrides.yaml`、`state.json`、`approvals.json`、`enrolled.json`、`notified.json`、`logs/`、`cache/`、`_probe/`。

---

## 目录结构

```text
main.py                      主程序入口（命令行、轮询抢报、审批、自启管理）
web_ui.py                    本地网页配置台（默认 http://127.0.0.1:18500）
mail_listener.py             独立邮件指令监听脚本
dry_run_test.py              离线干跑自测脚本（不联网、不报名）
config.example.yaml          主配置模板（含完整中文注释）
timetable.example.yaml       固定周课表模板
temp_overrides.example.yaml  临时调课规则模板
enroll/                      核心模块（登录、抓取、选课策略、学分统计、课表/日历冲突、推送通知）
tests/                       单元测试
LICENSE                      MIT 开源协议
```
