# 🌟 AstrBot MiHome Control

基于 [AstrBot](https://github.com/AstrBotDevs/AstrBot) 的米家智能家居云端控制插件，提供内置 Web 管理页、聊天指令、米家场景联动与受控 LLM Tool。

<div align="center">

[![Moe Counter](https://count.getloli.com/get/@astrbot_plugin_mihome?theme=moebooru)](https://github.com/674537331/astrbot_plugin_mihome)

[快速上手](#-快速上手) · [聊天指令](#-聊天指令速查) · [LLM Tool](#-llm-tool-能力与权限边界) · [设备支持](#-设备支持与专项能力) · [常见排障](#-常见问题与排障) · [更新日志](CHANGELOG.md)

</div>

> **当前版本：v8.3.0**（PR #29 候选版，待实机验收）。底层升级至 `mijiaAPI 5.0.0`，兼容旧配置与指令，新增动态设备能力、运行内观测历史与独立小爱播报。升级迁移与回滚细节见 [v8.3.0 升级与验收说明](docs/v8.3.0-migration.md)。

---

## ✨ 核心特性

* 🏠 **内置 Web 管理页**：在 AstrBot 插件详情页完成扫码登录、设备同步、批量别名/分类配置、场景同步与权限设置。
* 🎬 **米家场景（推荐）**：直接调用米家 APP 内的“手动执行”场景，兼容性和安全性更高，支持聊天指令与 LLM Tool。
* 📊 **中文状态与动态能力**：内置型号画像与大类模板自动翻译状态与单位；支持查看 MIoT 动态规格、运行内状态快照（24h）及观测历史（30 天 / 128 点，无后台轮询，重启或切号后清空）。
* 🛡️ **最小权限边界**：场景、设备控制与小爱播报 LLM Tool 均默认关闭，按 AstrBot 管理员权限、精确别名白名单与型号画像限制操作范围。
* 🔒 **本地凭证保护**：登录凭证保存于 `plugin_data`，插件校验文件类型并在 POSIX 平台限制为仅当前用户可读写（Windows 请通过运行账号与目录 ACL 隔离）。

---

## 🛠️ 环境要求与安装

* **AstrBot**：`>= 4.26.0`（4.24.2 缺少 `astrbot.api.web`，无法加载管理页）
* **Python**：`>= 3.12`
* **核心依赖**：`mijiaAPI==5.0.0`、`httpx[socks]==0.28.1`、`qrcode==8.2`、`mcp<2`

从 AstrBot 插件市场安装或更新时会自动安装 `requirements.txt`。手动部署请在 AstrBot 使用的 Python 环境中执行：

```bash
python -m pip install -r requirements.txt
```

> 从旧版本升级建议先备份插件配置与 `auth.json`，升级后同步一次设备与场景，详见 [升级与回滚说明](docs/v8.3.0-migration.md)。

---

## 🚀 快速上手

1. **扫码登录**：打开 AstrBot WebUI「插件 → 米家控制 → 米家管理」，点击「开始扫码登录」。推荐小米手机使用「设置 → 小米账号 → 右上角扫一扫」（若米家 APP 停在设备扫码页无法识别，可改用小米账号、微信或 QQ 扫码）。聊天指令 `/米家登录` 仅输出管理页引导。
2. **同步云端设备**：在「设备管理」点击「同步云端设备」（或发送 `/刷新米家`），拉取账号可见设备与 `spec_type` URN。
3. **配置别名与分类**：在管理页为设备填写别名（支持按当前筛选结果批量填充空白别名），再通过底部的「全部自动识别」或「剩余自动识别」生成分类。
   > v8.3.0 统一在管理页维护设备别名与分类，隐藏重复的原始 JSON 输入框，底层仍兼容原 `device_map` 与 `device_category_map`。
4. **开始使用**：
   * **场景联动（推荐）**：在米家 APP「智能 → + → 手动执行」创建命名清晰的场景 → 发送 `/米家场景列表` 同步缓存 → 执行 `/米家场景 晚安模式`。
   * **查询与控制**：发送 `/米家详情 客厅空调`、`/米家帮助 客厅空调` 或 `/米家控制 客厅空调 温度 26`。

---

## 🎮 聊天指令速查

| 指令 | 说明 | 示例 |
| :--- | :--- | :--- |
| `/米家帮助`（`/mihome_help`） | 查看完整指令总览 | `/米家帮助` |
| `/米家帮助 [别名]` | 查看该设备的常用属性、动作与指令示例 | `/米家帮助 扫地机` |
| `/米家登录` / `/米家状态` / `/米家登出` | 管理页登录引导 / 查看登录与最近控制状态 / 清除本地凭证 | `/米家状态` |
| `/刷新米家` | 同步云端设备列表（含 DID 与 model）并刷新本地档案 | `/刷新米家` |
| `/米家详情 [别名]` | 查看设备能力与实时中文状态 | `/米家详情 卧室净化器` |
| `/米家场景列表` | 同步并列出可执行的云端手动场景（同时更新 LLM 场景缓存） | `/米家场景列表` |
| `/米家场景 [场景名或 scene_id]` | 立即执行指定米家手动场景 | `/米家场景 晚安模式` |
| `/米家控制 [别名] [开/关]` | 基础电源开关控制 | `/米家控制 落地扇 开` |
| `/米家控制 [别名] [属性] [值]` | 设置设备属性（参考 `/米家帮助 [别名]`） | `/米家控制 空调 温度 26` |
| `/米家控制 [别名] [动作名]` | 触发设备动作（兼容中文、`_`、`-` 与空格） | `/米家控制 扫地机 开始清扫` |
| `/米家播报 [别名] [文本]` | 管理员向已授权小爱音箱播报单行纯文本 | `/米家播报 客厅音箱 记得关窗` |

**使用说明**：

* 存在多个同名场景时，插件会拒绝模糊执行并要求改用唯一 `scene_id` 或在米家 APP 中重命名。
* 休眠类设备（如体脂秤）建议唤醒后再读取状态；多设备联动优先使用米家手动场景。
* 若安装了 [astrbot_plugin_help](https://github.com/Kylerupinski/astrbot_plugin_help)，公开的 `/米家帮助` 会自动显示在 `/helps`；如需展开本插件的管理员命令，请在其配置中开启 `show_all_cmds`。

---

## 🤖 LLM Tool 能力与权限边界

WebUI「米家管理 → 场景与 Tool」与 AstrBot 原生「插件设置」共用同一份配置，任一入口保存后刷新另一侧即可读取最新值。

| Tool 分组 | 配置键 | 提供工具 | 默认状态 | 权限与范围约束 |
| :--- | :--- | :--- | :--- | :--- |
| **只读查看** | `enable_readonly_tool` | `list_configured_mihome_aliases`<br>`read_mihome_device_status_by_alias` | 关闭 | 仅限已配置别名的设备，每次调用实时读取状态 |
| **场景执行（推荐）** | `scene_tool` | `list_cached_mihome_scenes`<br>`execute_mihome_scene` | 关闭 | 建议保留 `admin_only: true`；读取最近同步的场景缓存执行 |
| **设备控制** | `control_tool` | `list_mihome_devices`<br>`inspect_mihome_device`<br>`control_mihome_device`<br>`call_mihome_action` | 关闭 | `admin_only: true`；须配置非空精确别名白名单 `allowed_devices` 且命中内置精确型号画像 |
| **独立播报** | `speaker_tool` | `broadcast_mihome_text` | 关闭 | 仅管理员，需在管理页绑定当前账号与音箱 DID；当前仅适配 `xiaomi.wifispeaker.oh2p` |

<details>
<summary><b>查看权限判定、批量控制与小爱播报细则（点击展开）</b></summary>

* **管理员判定**：`admin_only` 仅采信 AstrBot 管理员身份，群主与群管理员不参与权限计算。
* **场景缓存**：在米家 APP 新增、改名或删除场景后，请执行 `/米家场景列表` 或在管理页点击「同步场景目录」。
* **设备控制保护**：
  * `list_mihome_devices` 支持 `offset`、`limit`、`query` 分页筛选；建议先加入单台低风险设备并用 `inspect_mihome_device` 核对能力。
  * `control_mihome_device` 单批最多 5 项，整批预校验后顺序执行；实例内串行互斥，同设备操作间隔 ≥ 3 秒。
  * 派发中途如权限、映射或规格变化，会中止剩余项（记为 `not_sent`）并保留已完成结果；带参数动作仅允许精确画像已验证的参数结构。
  * 可选 `verify_state=true`（默认关闭）在批次末尾单次回读可读属性的最终状态。
  * 返回状态含义：`success` 为云端确认；`unconfirmed` 中 `gateway_accepted` 表示网关已接收、`unknown` 需先核对设备实况；`not_sent` 表示未下发。
* **小爱播报限制**：仅接受 ≤ 500 字单行纯文本，同一音箱冷却 10 秒。插件自身日志不主动记录播报正文，但 AstrBot 对话记录与宿主工具链路仍可能保留原文。

</details>

---

## 📦 设备支持与专项能力

插件按 **精确型号画像（`MODEL_PROFILES`）→ 类别模板兜底 → 云端原始规格探测** 的顺序解析设备能力。动态探测仅用于状态展示与诊断；未列在矩阵中的设备仍可通过米家场景、只读检查或管理页查看原始能力。

| 设备型号 | 专项能力说明 |
| :--- | :--- |
| `cuco.plug.v3`<br>米家智能插座 3 | 电源、童锁、指示灯、上电状态及切换动作；实时功率（W）与用电量展示（按 `0.01 kWh` 自动换算为 `kWh`） |
| `chuangmi.camera.ipc009`<br>米家摄像头 | 在「设备管理 → 状态」支持获取/停止临时 HLS 取流（地址仅在已登录管理页可见），支持夜视、翻转与录制模式控制 |
| `xiaomi.wifispeaker.oh2p`<br>小爱音箱 | 支持独立纯文本播报（`/米家播报` 与 `broadcast_mihome_text`），需在管理页按当前账号与 DID 授权 |
| `lumi.acpartner.mcn04`<br>空调伴侣 | 管理页支持读取云端 `7.1` 月度耗电原始统计值（具体单位与周期以实机核实为准） |

完整适配列表见 [设备支持矩阵](docs/device_support_matrix.md)。

---

## ❓ 常见问题与排障

| 现象 | 排查与处理建议 |
| :--- | :--- |
| 看不到「米家管理」 | 确认 AstrBot `>= 4.26.0`（4.24.2 缺少 `astrbot.api.web`），升级后重载插件或重启 AstrBot。 |
| 启动报 `_ARC4.pyd` 缺失 | 在 AstrBot 的 Python 环境中执行 `python -m pip install --force-reinstall --no-cache-dir pycryptodome==3.23.0` 后重启。 |
| 提示缺少 `spec_type` / 拒绝控制 | 在管理页重新「同步云端设备」拉取完整 URN；无有效规格的设备可改用米家场景控制。 |
| 登录凭证文件无法读取 | 在「米家管理」执行退出登录，确认清理本地凭证与缓存后重新扫码。 |
| 设备找不到 / 共享异常 | 优先使用设备主账号扫码登录，并确认米家账号地区一致。 |
| 详情页仅英文属性 | 设备未命中内置型号画像且未设分类，请在管理页执行自动识别或手动指定分类。 |
| 实况获取失败 / 请求被拒绝 | 设备可能离线或处于休眠（如体脂秤）；请求被拒请检查是否写入了只读属性或值越界，参考 `/米家帮助 [别名]`。 |
| 网络异常 / 超时 | 可能为 TLS 断连或云端限流，稍后重试。 |
| LLM 控制范围为空 / 配置未同步 | 开启 `control_tool` 后须选择非空精确别名白名单并命中型号画像；WebUI 与原生设置保存后刷新另一侧即可同步。 |
| 批次操作部分成功 | 批次按顺序执行并保留已完成项结果，请核对未确认或 `not_sent` 项后重试。 |

---

## 🧰 开发、反馈与许可

<details>
<summary><b>维护者工具与提交新设备适配（点击展开）</b></summary>

### 维护者检查脚本

仓库内 [tools/maintenance](tools/maintenance/README.md) 提供项目校验、`mijiaAPI` 上游核对与性能基线脚本：

```bash
python tools/maintenance/check_project.py --all
python tools/maintenance/check_upstream.py
python tools/maintenance/performance_baseline.py --include-tests
```

### 反馈未适配设备

欢迎提交 Issue 协助完善 `MODEL_PROFILES`，请**仅提供**：

* 设备 `model`
* 人工检查并脱敏后的规格 JSON
* 期望的中文名称、可读属性或动作说明

> ⚠️ 提交前务必删除 DID、Token、Cookie、账号、家庭、房间等敏感信息，**严禁上传** `auth.json`、`state.json` 或完整运行日志。

</details>

* **致谢**：[Do1e/mijia-api](https://github.com/Do1e/mijia-api)（核心协议驱动）
* **开源许可**：本项目采用 **GPL-3.0** 强 Copyleft 许可证；使用、修改或分发代码时请遵守 GPL-3.0 及其兼容许可要求。
* **免责声明**：使用本插件产生的直接或间接后果由用户自行承担；请合理评估米家账号授权风险并严格限定管理员与白名单范围；米家设备型号与固件差异较大，内置画像无法覆盖所有机型；提交真实控制相关 PR 时请一并补齐权限边界、失败处理与回归测试。

---

*如果这个插件对你有帮助，欢迎点一个 ⭐ Star！*
