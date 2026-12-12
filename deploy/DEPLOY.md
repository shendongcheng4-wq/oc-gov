# oc-gov 服务器部署说明

这个包是**服务端形态**：Linux 上一条命令装成 systemd 服务，Windows 上一条命令注册成开机自启。
两种形态跑的是同一份代码，`deploy/linux/` 和 `deploy/windows/` 只是两套启动/托管脚本。

包内不含：业务数据（督办台账、会议、会话、审计）、登录口令、API key、模型文件。
这些都在这台服务器上首次启动时生成。

---

## 一、先看三条硬约束

这三条决定了部署方式，绕不过去：

| 约束 | 含义 | 后果 |
|---|---|---|
| **单进程** | 状态是 `data/` 下的 JSON 文件，读写靠进程内锁串行 | **绝不能**上 gunicorn 多 worker、PM2 cluster、或同时起两份。两个进程会互相覆盖数据。 |
| **只监听 127.0.0.1** | 程序默认只绑本机回环 | 对外必须走 Nginx 反代（本包已给配置）。没有内置 TLS、限流、来源控制。 |
| **数据在程序目录里** | `data/` 有 7 处路径写死在「程序目录/data」，不认 `OCGOV_DATA` 全量搬迁 | 装好后**不要**单独搬 `data/`。升级用安装脚本覆盖代码，`data/` 自动保留。 |

```
用户浏览器 ──HTTPS 443──> Nginx（TLS / 限流 / 访问控制）
                            │
                            └──HTTP 127.0.0.1:8090──> oc-gov（单进程 Python）
                                                        └── data/  （JSON 文件）
```

---

## 二、Linux 部署（推荐）

适用：Ubuntu 20.04+ / Debian 11+ / CentOS 7+ / Rocky / 麒麟 / 统信。

### 1. 上传并解包

```bash
scp oc-gov-server-*.tar.gz root@服务器:/tmp/
ssh root@服务器
mkdir -p /opt && cd /opt
tar xzf /tmp/oc-gov-server-*.tar.gz
cd oc-gov-server-*          # 解压出来的目录
```

### 2. 一条命令装完

```bash
sudo bash deploy/linux/install.sh
```

它会依次做这些事（每一步都有输出，失败会明确报错并停下）：

1. 检查 Python ≥ 3.11 和 `venv` 模块，检查 8090 端口是否空闲；
2. 建一个不可登录的系统账号 `ocgov`；
3. 把代码复制到 `/opt/oc-gov`；
4. 建 `.venv`，装 `pypdfium2`（PDF 解析，装不上只警告、不中断）；
5. 把 `seed/` 里的知识库（法规库 + 制度库 + 向量索引，约 3 MB）铺进 `data/`；
6. 生成 `config/local.env`（`OCGOV_HOST=127.0.0.1`、`OCGOV_PORT=8090`）；
   未登录一律停在登录页（匿名只剩公开指标），首次启动的口令从 journal 里取；
7. 注册 `oc-gov.service`、开机自启、启动，等 `/api/health` 返回 200；
8. 从 journal 里把首次登录口令打出来。

可选参数：

```bash
sudo bash deploy/linux/install.sh --dir /srv/oc-gov --port 9000
sudo bash deploy/linux/install.sh --with-embeddings   # 额外装 fastembed
sudo bash deploy/linux/install.sh --no-start          # 只准备环境
```

**脚本可以重复执行**：代码会被覆盖成新版本，`data/` 和 `config/local.env` 保留。这就是升级方式。

### 3. 记下口令

安装最后会打印：

```
首次启动：已生成登录口令 张市长（mayor） XXXX-XXXX-XXXX
```

这是 **pbkdf2 哈希存储，明文只打印这一次**。立刻记到密码库里。
忘了就删 `data/credentials.json` 重启，会重新生成（所有已有登录会话同时失效）。

### 4. 上 Nginx + HTTPS

```bash
# 改三处：server_name、证书路径、以及后端端口（若改过 --port）
vi /opt/oc-gov/deploy/linux/nginx-oc-gov.conf

cp /opt/oc-gov/deploy/linux/nginx-oc-gov.conf /etc/nginx/conf.d/oc-gov.conf
nginx -t && systemctl reload nginx
```

证书三种来路，按现场情况选：

```bash
# A. 公网域名 —— certbot 自动签发+续期
apt install -y certbot python3-certbot-nginx        # 或 dnf install -y certbot python3-certbot-nginx
certbot --nginx -d gov.example.cn

# B. 政务内网有内部 CA —— 把 fullchain.pem / privkey.pem 放到服务器上，改配置里的路径
#    注意：内网 CA 根证书要发到每台客户机的「受信任的根证书颁发机构」，否则浏览器红脸

# C. 临时演示、没有证书 —— 自签（浏览器会有警告，仅用于验收演示）
openssl req -x509 -newkey rsa:2048 -nodes -days 365 \
  -keyout /etc/ssl/private/oc-gov.key -out /etc/ssl/certs/oc-gov.crt \
  -subj "/CN=gov.example.cn"
```

配置里的两个关键点，改的时候别删：

- `location = /api/ask/stream` 里的 **`proxy_buffering off`** —— 关掉的话，流式回答会攒到最后一次性蹦出来，看着像卡死；
- **`client_max_body_size 50m`** —— 材料助手和知识库上传，默认 1 MB 会直接 413。

### 5. 验证

```bash
curl -k https://gov.example.cn/api/health      # 期望 200 和一段 JSON
journalctl -u oc-gov -n 30 --no-pager          # 看启动日志
```

浏览器打开 `https://gov.example.cn`，用第 3 步的口令登录。

---

## 三、Windows Server 部署

适用：Windows Server 2016/2019/2022，或 Win10/11 当服务器用。

### 1. 解包

把 `oc-gov-server-*.zip` 解压到 `D:\` 这类普通目录（**不要放 C:\Program Files**，写文件需要管理员权限，数据会存不下来）。

### 2. 一条命令装完

以**管理员身份**打开 PowerShell：

```powershell
cd D:\oc-gov-server-20261208
powershell -ExecutionPolicy Bypass -File deploy\windows\install.ps1
```

它做的事和 Linux 脚本一一对应：检查 Python → 复制到 `C:\oc-gov` → 建 venv → 铺知识库 → 生成 `config\local.env` → 注册计划任务（**计算机启动时、SYSTEM 账户**）→ 启动 → 从 `logs\server.log` 里读出首次口令。

```powershell
... -InstallDir D:\oc-gov -Port 8090     # 换目录/端口
... -WithEmbeddings                       # 额外装 fastembed
```

### 3. 关于「服务」

这里用的是**计划任务**而不是 Windows 服务：把控制台程序注册成服务需要 NSSM / winsw 这类包装器，政务内网往往下不下来、也过不了软件白名单。计划任务的「计算机启动时」+ SYSTEM 账户效果等同开机自启，且零外部依赖。

```powershell
Start-ScheduledTask -TaskName oc-gov
Stop-ScheduledTask  -TaskName oc-gov
Get-Content C:\oc-gov\logs\server.log -Tail 60 -Wait
```

### 4. 上 Nginx + HTTPS

1. 下载 nginx for Windows（`nginx.org/download`），解压到 `C:\nginx`；
2. `C:\nginx\conf\nginx.conf` 的 `http { }` 里加一行 `include conf.d/*.conf;`；
3. 把 `deploy\windows\nginx-oc-gov.conf` 复制成 `C:\nginx\conf\conf.d\oc-gov.conf`，改域名和证书路径（证书放 `C:\nginx\conf\certs\`）；
4. 校验并启动：

```powershell
cd C:\nginx
.\nginx.exe -t
.\nginx.exe
New-NetFirewallRule -DisplayName "oc-gov HTTPS" -Direction Inbound -LocalPort 443 -Protocol TCP -Action Allow
```

**防火墙只放行 443，不要放行 8090** —— 8090 是内部回环端口，直接暴露等于绕过 TLS 和限流。

已经有 IIS 的话可以不装 nginx：用 IIS + ARR 反代到 `http://127.0.0.1:8090`，同样要**关掉响应缓冲**。

---

## 四、首次登录

- 不登录也能看全部看板、罗盘、指标 —— 只读不拦；
- 一切写操作（建档、流转、催办、建会、改阈值）都会 401 并留审计记录；
- 登录后按三档身份判定：市领导 ⊃ 分管领导 ⊃ 委办局，越权会被挡下并说明理由。

想固定某个口令（批量部署时有用）：在 `config/local.env` 里加一行 `OCGOV_PASSWORD=你的口令`，重启服务。
注意这会让**所有身份共用同一个口令**，只建议单管理员场景用。

---

## 五、接模型

不配模型也能跑：问数会退回规则解析，罗盘、看板、督办、会议、材料助手都不受影响 —— 少的是自由问句的理解能力。

两种接法：

**A. 页面上配（推荐）**：登录 → 右上角模型胶囊 → 「模型配置」→ 新增服务商，填 Base URL（要带 `/v1`）、模型名、API Key → 「测试连通性」（真发一次请求）。

**B. 配置文件**：编辑 `config/local.env`

```ini
OCTOP_LLM_BASE_URL=http://10.0.0.5:8099/v1
OCTOP_LLM_MODEL=local-qwen38-27b
OCTOP_LLM_API_KEY=local
```

改完 `systemctl restart oc-gov`（Windows：`Stop-ScheduledTask` + `Start-ScheduledTask`）。

本包**不含模型，也不含推理服务**。要本地推理，另外起一个 OpenAI 兼容服务（llama.cpp / vLLM / Ollama 都行），把地址填进来。

---

## 六、可选依赖

| 包 | 装了得到什么 | 不装会怎样 |
|---|---|---|
| `pypdfium2` | 能上传 PDF、逐页看原文 | PDF 被拒收并说明缺组件，其它格式不受影响（安装脚本已默认装） |
| `fastembed` | 语义检索：换种说法也能召回 | 退回关键词（bigram）匹配，功能照常，搜得笨一点 |

fastembed 有个地方容易白忙：**模型权重不会自动下载**（刻意设计，内网不静默外联）。装完包还要把 `bge-small-zh-v1.5` 放进缓存目录：

- Linux：`/opt/oc-gov/models/hf/bge-small-zh-v1.5/`（unit 里已设 `HF_HOME`）
- Windows：`C:\oc-gov\models\hf\bge-small-zh-v1.5\`

放完重启服务；漏了不会报错，只是继续走关键词检索。已有的向量索引仍然有效（`data/rag_idx/` 已随包带走）。

---

## 七、数据、备份、升级

### 数据目录

`data/` 下全是 JSON / SQLite，没有数据库进程。随包带走的只有知识库：

```
data/law.json        法条库（册 + 条已切好）
data/law_src/        法规原文 + manifest
data/doc_src/        制度、政策解读原文
data/rag.json        知识库目录
data/rag_files/      原文落盘（"查看全文"用）
data/rag_idx/        每库一个 SQLite 向量索引
```

首次启动后新增的是业务与运行时状态：`oversight-state.json`（督办台账）、`meetings.json`、`chats.json`、`credentials.json`、`sessions.json`、`audit.jsonl`、`models.json`。

### 备份

```bash
# Linux：停服务再备份，避免拷到写一半的文件
systemctl stop oc-gov
tar czf /backup/oc-gov-$(date +%F).tar.gz -C /opt/oc-gov data config/local.env
systemctl start oc-gov
```

```powershell
Stop-ScheduledTask -TaskName oc-gov
Compress-Archive -Path "C:\oc-gov\data","C:\oc-gov\config" -DestinationPath "D:\backup\oc-gov-$(Get-Date -f yyyyMMdd).zip"
Start-ScheduledTask -TaskName oc-gov
```

`credentials.json` / `sessions.json` 可以不备份（删了会重建）；`models.json` 和 `config/local.env` 含 key，备份文件要按敏感资料保管。

### 升级

```bash
# 新包解压到别处，然后重跑安装脚本即可，data/ 与 local.env 不动
sudo bash deploy/linux/install.sh
```

Windows 同理，重跑 `install.ps1`。

---

## 八、排查表

| 现象 | 原因与处理 |
|---|---|
| `systemctl status` 显示 `status=203/EXEC` | `.venv` 里的 python 不可执行，或目录属主不对。`chown -R ocgov:ocgov /opt/oc-gov` |
| 服务起来但页面打不开，Nginx 502 | 后端没在 8090 上。`curl 127.0.0.1:8090/api/health` 先确认；再看 `journalctl -u oc-gov -n 50` |
| 上传材料 413 | Nginx 的 `client_max_body_size` 还是默认 1 MB |
| 流式回答要等很久才一次性出来 | `/api/ask/stream` 的 `proxy_buffering off` 丢了 |
| 页面一片空白 | 浏览器太旧，需要 Chrome / Edge 111+。政务内网旧版 Chrome、IE 一律不行 |
| 提示端口被占用 | 服务已经在跑；`ss -ltnp | grep 8090` 看是谁。换端口用 `--port` 重装 |
| Nginx 502，但 `curl 127.0.0.1:8090/api/health` 正常 | SELinux 拦了反代连接（CentOS / Rocky / 麒麟常见）。执行 `setsebool -P httpd_can_network_connect 1` |
| Nginx 静态文件能开、`/api/*` 全 502 | 同上；另外确认 `upstream` 里的端口与 `--port` 一致 |
| 重启后数据没了 | 程序目录不可写（常见于 `C:\Program Files` 或 root 属主）。看日志里有没有「尚无口令记录，请检查 data/ 是否可写」 |
| 登录口令忘了 | 删 `data/credentials.json` 重启，新口令会打印在日志里 |
| 重启后服务没自动起 | Linux：`systemctl is-enabled oc-gov`；Windows：`Get-ScheduledTask oc-gov` 看 State |

---

## 九、上线前安全清单

- [ ] **改端口/口令后重新确认**：默认口令是随机生成的，不要改成 `123456`；
- [ ] 防火墙只开 443（和必要的 22/3389），**不开 8090**；
- [ ] `config/local.env`、`data/models.json` 权限收紧（安装脚本已处理 Windows 侧 `config` 目录 ACL，Linux 侧是 `750`）；
- [ ] `data/audit.jsonl` 定期归档，这是写操作的唯一流水；
- [ ] 确认 Nginx 上没开 `autoindex`，没有把 `/opt/oc-gov` 或 `C:\oc-gov` 挂成静态目录；
- [ ] 演示数据要说明白：11 个指标里只有 GDP 是公开发布的年度真实值（2025 年 1746.29 亿元），其余是构造的演示数据，别拿去当汇报依据（详见 `README.md` 的「这个页面没证明什么」）。

---

## 十、目录速查

```
app/                  main.py（HTTP 层）、workbench.py（聚合层）、web/index.html（单文件前端）
core/                 业务规则（指标、问数、督办、会议、知识库、鉴权……）
config/               govdata.json（接口配置）、local.env（本地密钥，安装时生成）
experts/ plugins/     专家定义与插件
tools/                运维脚本（law_import / doc_import / rag_reembed）
seed/                 知识库种子（安装时铺进 data/）
data/                 运行时数据（安装后才有）
deploy/linux/         install.sh、oc-gov.service、nginx-oc-gov.conf
deploy/windows/       install.ps1、start-server.cmd、nginx-oc-gov.conf
deploy/seed_kb.py     铺知识库素材（两套安装脚本共用）
README.md             项目全貌与已知局限
```
