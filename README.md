# wecom-reader

企业微信（WeCom）本地聊天记录读取工具。从 WXWork.exe 进程内存提取密钥，解密本地 SQLite 数据库，提供 CLI / Python 库 / Web UI 三种访问方式。

## 原理

企业微信使用 wxSQLite3 AES-128-CBC 加密本地数据库：

- 密钥长度：16 字节（128 bit）
- 密钥数量：**一个全局密钥**解密所有数据库（比个人微信简单得多）
- 加密方式：每页独立派生 key/IV，无 HMAC，无 PBKDF2
- 密钥提取：通过 Windows API 读取 WXWork.exe 进程内存

## 安装

```bash
pip install pycryptodomex click flask
```

## 使用

### CLI

```bash
# 提取密钥 + 解密所有数据库（需要管理员权限，WXWork.exe 运行中）
python -m wecom_reader.cli init --db-dir "E:\WXWork\<account_id>\Data"

# 查看状态
python -m wecom_reader.cli status

# 列出会话
python -m wecom_reader.cli sessions --limit 20

# 查看消息
python -m wecom_reader.cli messages R:12345 --limit 50

# 搜索消息
python -m wecom_reader.cli search "关键词"

# 查看联系人
python -m wecom_reader.cli contacts --keyword "张三"

# 导出全部消息、会话、联系人和附件到带时间戳的目录
python -m wecom_reader.cli --decrypted-dir ".\\wxwork_decrypted" export-all `
  --output-dir "D:\wecom_raw_data" `
  --media-dir "F:\\DOCUMENT\\System\\Documents\\WXWork\\<account_id>\\Cache"
```

`export-all` 会生成 `messages.json`、`sessions.json`、`contacts.json`、
`attachments.json` 和 `manifest.json`，并按 `image`、`video`、`voice`、
`file`、`custom_emoji` 分类复制本机已经缓存的媒体。消息的原始 SQLite 字段
保存在 `messages.json` 的 `raw_fields` 中，二进制值用 Base64 封装。企微尚未
写入本机 Cache 的文件会保留附件元数据并标记为 `available: false`。附件条目
还会整理原始消息中的下载 URL 和 `v1_` 文件令牌到 `download_hints`，供归档规则
继续处理。下载线索不代表文件字节已经可读，未缓存文件仍需通过有效的会话存档
SDK `sdkfileid` 获取。

### Python 库

```python
from wecom_reader import WeComReader

reader = WeComReader(db_dir="E:/WXWork/<account_id>/Data")
reader.init()  # 提取密钥 + 解密

sessions = reader.list_sessions(limit=10)
msgs = reader.get_messages("R:12345", limit=50)
results = reader.search_messages("关键词")
contacts = reader.contacts(keyword="张三")
```

### Web UI

```bash
python -m wecom_reader.web --db-dir "E:\WXWork\<account_id>\Data"
# 浏览器打开 http://127.0.0.1:8765
```

会话列表会展示最新一条消息摘要。群聊摘要包含发送者，图片、视频、语音、文件和
合并转发等消息会显示对应的类型提示。摘要随解密数据库更新，并在网页轮询会话列表时同步刷新。

### Docker

```bash
# 将明文或已解密的数据库放入 ./wecom_data
docker compose up --build -d
# 浏览器打开 http://127.0.0.1:18765
```

容器将 `./wecom_data` 挂载到 `/data`，并将解密结果保存在
`./wxwork_decrypted`。从 WXWork.exe 进程提取密钥需要 Windows，Linux
容器无法访问该进程内存。请先在 Windows 主机的项目目录执行以下命令，
完成解密后再打开 Docker 页面：

```powershell
cd "<project-root>"
python -m pip install -e .
python -m wecom_reader.cli --db-dir "E:\WXWork\<account_id>\Data" --decrypted-dir ".\wxwork_decrypted" init --verbose
docker compose up -d
```

如果需要在网页中显示本机缓存的图片、视频、语音和文件，请在项目根目录
创建 `.env`，填写企业微信账号的 `Cache` 目录：

```dotenv
WECOM_MEDIA_ROOT=E:/WXWork/<account_id>/Cache
```

媒体缓存位于 `Cache/Image`、`Cache/Video`、`Cache/Voice` 和 `Cache/File`。
网页会定期扫描最近 48 小时的本机媒体缓存，并把找到的文件复制到项目的
`media_archive` 目录。打开较早的聊天记录时，也会归档该页中已缓存的附件。
图片、视频、语音和普通文件都可以从网页打开或播放。

语音消息优先显示企微数据库自带的语音转文字结果。数据库中没有转写的语音，
会由 Docker 内的 Whisper 在本机 CPU 上转写，音频保存在 `media_archive`，
原始 Silk 同时会生成网页可播放的 WAV 副本。转写保存在
`media_archive/voice_transcripts.sqlite3`。首次需要转写时会下载
`small` 中文语音模型到 `whisper_models`，之后复用本地模型。模型下载会花一些
时间，识别在后台执行。可在 `.env` 中设置 `WECOM_ASR_MODEL=base` 加快 CPU
转写，代价是识别准确度可能降低。

自动归档只能处理已经进入 WXWork `Cache` 的媒体。企业微信数据库中的部分文件
只有内部标识，没有可直接下载的地址，因此不会通过猜测接口或绕过客户端权限
下载。要覆盖这类未缓存文件，需要企业微信管理端启用并授权会话内容存档，再
接入官方会话存档 API。

Docker 容器本身无法扫描 Windows 进程内存。Windows 主机上的 watcher 复用已提取
的密钥，将数据库主文件和已提交的加密 `.db-wal` 页面一起解密到一致快照。
企业微信保持运行即可，网页会自动轮询当前会话。

在 Windows 主机启动持续同步：

```powershell
cd "<project-root>"
.\watch_wecom.ps1
```

脚本默认选择最近更新的企微账号数据库目录，重新登录后再次启动会自动切到新账号。
脚本会在 watcher 异常退出后自动重启。需要长期运行时，可以把它注册为当前用户登录后自动启动的任务：

```powershell
$project = "<project-root>"
$script = Join-Path $project "watch_wecom.ps1"
$action = New-ScheduledTaskAction -Execute "powershell.exe" `
  -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$script`"" `
  -WorkingDirectory $project
$trigger = New-ScheduledTaskTrigger -AtLogOn
Register-ScheduledTask -TaskName "WecomReaderWatcher" -Action $action -Trigger $trigger -Force
Start-ScheduledTask -TaskName "WecomReaderWatcher"
```

查看任务状态：

```powershell
Get-ScheduledTask -TaskName "WecomReaderWatcher"
Get-ScheduledTaskInfo -TaskName "WecomReaderWatcher"
```

停止同步时运行 `.\stop_watch.ps1`。下次登录 Windows 时，任务会再次启动。

也可以通过 `WECOM_DB_DIR` 指定固定目录。脚本默认每 1 秒检查一次，也可以设置间隔：

```powershell
.\watch_wecom.ps1 -Interval 3
```

网页每 1 秒检查新消息。尚未提交到 WAL 的事务仍会有短暂延迟，完全退出企业微信
后再执行一次 `init`，可以得到最完整的最终快照。

停止持续同步：

```powershell
.\stop_watch.ps1
```

`pip install pycryptodomex click flask` 只会安装依赖，不会安装当前项目。
如果不执行 `cd` 或 `pip install -e .`，Python 会报 `No module named
wecom_reader`。容器刷新按钮可以读取已有的解密数据，但无法替代 Windows
端的进程内存扫描。

## 数据库结构

| 数据库 | 内容 | 大小 |
|--------|------|------|
| message.db | 聊天消息（130万+条） | ~770MB |
| session.db | 会话列表（5800+个） | ~22MB |
| user.db | 联系人/用户信息 | ~8MB |
| file.db | 文件传输记录 | ~158MB |
| calendar_r7.db | 日程信息 | ~2.5MB |
| crm.db | CRM 数据 | ~424KB |

## 会话 ID 格式

| 前缀 | 类型 |
|------|------|
| `R:<数字>` | 群聊 |
| `S:<数字>_<数字>` | 单聊 |
| `M:<数字>` | 微信联系人 |
| `O:<数字>` | 应用/公众号 |
| `Y:<数字>` | 系统会话 |

Web 侧栏也会将群聊细分为“内部群 / 外部群”，将单聊细分为“企微同事 / 微信客户”，
并提供对应筛选。群聊优先依据企微会话的外部群标记和成员外部联系人 ID 判断。单聊
依据外部联系人关系表及个人微信联系人 ID 判断。系统服务号和智能助手不会仅因出现在
外部联系人索引中就被归为客户。

## 依赖

- Python >= 3.10
- pycryptodomex >= 3.20（AES 解密）
- click >= 8.0（CLI 框架）
- flask >= 3.0（Web UI，可选）

## 致谢

- [wechat-decrypt](https://github.com/ylytdeng/wechat-decrypt) — 企微解密参考实现
- [CipherTalk (密语)](https://github.com/ILoveBingLu/miyu) — WCDB 架构参考

## 免责声明

本工具仅供个人数据备份和学习研究使用。请遵守企业微信服务条款和当地法律法规。
