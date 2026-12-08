#!/usr/bin/env bash
# oc-gov 服务端安装脚本（Linux：Ubuntu / Debian / CentOS / Rocky 通用）
#
#   sudo bash deploy/linux/install.sh                      # 装到 /opt/oc-gov，端口 8090
#   sudo bash deploy/linux/install.sh --dir /srv/oc-gov    # 换目录
#   sudo bash deploy/linux/install.sh --port 9000
#   sudo bash deploy/linux/install.sh --with-embeddings    # 额外装 fastembed（语义检索，需先放模型权重）
#   sudo bash deploy/linux/install.sh --no-start           # 只准备环境，不起服务
#
# 这个脚本可以重复执行：代码会被覆盖成新版本，data/ 与 config/local.env 一律保留。
set -euo pipefail

DIR="/opt/oc-gov"
USER_NAME="ocgov"
PORT="8090"
SERVICE="oc-gov"
WITH_EMBEDDINGS=0
DO_START=1

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dir) DIR="$2"; shift 2 ;;
    --user) USER_NAME="$2"; shift 2 ;;
    --port) PORT="$2"; shift 2 ;;
    --service) SERVICE="$2"; shift 2 ;;
    --with-embeddings) WITH_EMBEDDINGS=1; shift ;;
    --no-start) DO_START=0; shift ;;
    -h|--help) sed -n '2,12p' "$0"; exit 0 ;;
    *) echo "未知参数：$1"; exit 2 ;;
  esac
done

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"

ok()   { printf '\033[32m[ok]\033[0m %s\n' "$*"; }
info() { printf '\033[36m[..]\033[0m %s\n' "$*"; }
warn() { printf '\033[33m[!]\033[0m %s\n' "$*"; }
die()  { printf '\033[31m[x]\033[0m %s\n' "$*" >&2; exit 1; }

# ---------------------------------------------------------------- 前置检查
[[ "$(id -u)" -eq 0 ]] || die "需要 root：请用 sudo bash deploy/linux/install.sh"

PY=""
for cand in python3.13 python3.12 python3.11 python3; do
  if command -v "$cand" >/dev/null 2>&1; then
    if "$cand" -c 'import sys; sys.exit(0 if sys.version_info >= (3,11) else 1)' 2>/dev/null; then
      PY="$cand"; break
    fi
  fi
done
[[ -n "$PY" ]] || die "需要 Python 3.11+。Debian/Ubuntu: apt install -y python3 python3-venv；CentOS/Rocky: dnf install -y python3"
PYVER="$("$PY" -c 'import platform; print(platform.python_version())')"
ok "Python $PYVER ($PY)"

"$PY" -c 'import venv' 2>/dev/null || die "缺少 venv 模块。Debian/Ubuntu: apt install -y python3-venv"

if ss -ltn 2>/dev/null | grep -q ":${PORT} " || netstat -ltn 2>/dev/null | grep -q ":${PORT} "; then
  die "端口 $PORT 已被占用。换一个：sudo bash install.sh --port 8091"
fi

# ---------------------------------------------------------------- 服务账号
if ! id "$USER_NAME" >/dev/null 2>&1; then
  useradd --system --home-dir "$DIR" --shell /usr/sbin/nologin "$USER_NAME" 2>/dev/null \
    || useradd --system --home-dir "$DIR" --shell /sbin/nologin "$USER_NAME"
  ok "已创建系统账号 $USER_NAME（不可登录）"
else
  ok "账号 $USER_NAME 已存在"
fi

# ---------------------------------------------------------------- 铺代码
mkdir -p "$DIR"
if [[ "$SRC" != "$DIR" ]]; then
  info "复制程序到 $DIR ..."
  # 不带 .venv：那是构建机上的，路径写死不可搬迁
  tar -C "$SRC" -cf - --exclude=.venv --exclude=__pycache__ --exclude=.git \
      --exclude='*.pyc' . | tar -C "$DIR" -xf -
  ok "代码就位"
else
  ok "已在目标目录，跳过复制"
fi

# ---------------------------------------------------------------- venv 与依赖
info "创建虚拟环境 ..."
if [[ ! -x "$DIR/.venv/bin/python" ]]; then
  "$PY" -m venv "$DIR/.venv"
fi
# pip 自身升级失败不能中断安装：内网机器大概率没有 PyPI 出口，
# 而程序核心是纯标准库，本来就不需要装任何东西。
"$DIR/.venv/bin/python" -m pip install --upgrade pip -q 2>/dev/null \
  || warn "pip 升级失败（无外网？），不影响运行"
ok "venv：$("$DIR/.venv/bin/python" -V 2>&1)"

# 核心是纯标准库，这里只装「装了才有、不装会拒绝 PDF」的解析器。
info "安装 PDF 解析（pypdfium2）..."
if "$DIR/.venv/bin/pip" install -q "pypdfium2==5.15.2"; then
  ok "pypdfium2 已装，支持上传 PDF"
else
  warn "pypdfium2 装不上（可能无外网）。程序照常运行，PDF 会被拒收并提示缺组件。"
fi

if [[ "$WITH_EMBEDDINGS" == "1" ]]; then
  info "安装 fastembed（语义检索）..."
  if "$DIR/.venv/bin/pip" install -q "fastembed==0.9.1"; then
    ok "fastembed 已装"
    warn "还差模型权重：把 bge-small-zh-v1.5 放进 $DIR/models/hf/（unit 里已设 HF_HOME），"
    warn "否则仍走关键词检索。不发请求下载是刻意设计，内网不静默外联。"
  else
    warn "fastembed 装不上，退回关键词检索 —— 功能照常。"
  fi
fi

# ---------------------------------------------------------------- 铺知识库
info "导入知识库素材 ..."
"$DIR/.venv/bin/python" "$DIR/deploy/seed_kb.py" --src "$DIR/seed" --dst "$DIR/data"

# ---------------------------------------------------------------- 配置文件
if [[ ! -f "$DIR/config/local.env" ]]; then
  cat > "$DIR/config/local.env" <<EOF
# 模型服务配置（OpenAI 兼容接口）。不配也能跑：问数退回规则解析。
# 也可以完全不改这个文件，登录后在页面右上角「模型配置」里填。
# OCTOP_LLM_BASE_URL=https://api.deepseek.com/v1
# OCTOP_LLM_MODEL=deepseek-chat
# OCTOP_LLM_API_KEY=sk-your-key-here

# 监听地址：保持 127.0.0.1，由 Nginx 反代对外；只有确认过网络边界才改成 0.0.0.0
OCGOV_HOST=127.0.0.1
OCGOV_PORT=$PORT
EOF
  ok "已生成 config/local.env"
else
  ok "保留已有 config/local.env"
fi

# ---------------------------------------------------------------- systemd
info "安装 systemd 服务 ..."
sed -e "s|__DIR__|$DIR|g" -e "s|__USER__|$USER_NAME|g" -e "s|__PORT__|$PORT|g" \
  "$DIR/deploy/linux/oc-gov.service" > "/etc/systemd/system/${SERVICE}.service"
systemctl daemon-reload
systemctl enable "$SERVICE" >/dev/null
ok "已注册 ${SERVICE}.service，开机自启"

chown -R "$USER_NAME":"$USER_NAME" "$DIR"
chmod 750 "$DIR/data"

if [[ "$DO_START" == "0" ]]; then
  warn "按 --no-start 未启动。手动启动：systemctl start $SERVICE"
  exit 0
fi

if ! systemctl restart "$SERVICE"; then
  warn "服务启动失败，下面是最新日志："
  journalctl -u "$SERVICE" -n 60 --no-pager 2>/dev/null || true
  die "安装未完成。修掉上面的报错后重跑本脚本，data/ 与 local.env 不会丢。"
fi

info "等待服务就绪 ..."
READY=0
for _ in $(seq 1 40); do
  if "$DIR/.venv/bin/python" - "$PORT" <<'PY'
import sys, urllib.request
try:
    with urllib.request.urlopen(f"http://127.0.0.1:{sys.argv[1]}/api/health", timeout=2) as r:
        sys.exit(0 if r.status == 200 else 1)
except Exception:
    sys.exit(1)
PY
  then
    READY=1
    break
  fi
  sleep 1
done

echo
if [[ "${READY:-0}" == "1" ]]; then
  ok "服务已就绪：http://127.0.0.1:${PORT}/api/health"
else
  warn "40 秒内没起来。看日志：journalctl -u $SERVICE -n 60 --no-pager"
fi

echo "---------------------------------------------------------------"
echo "首次启动生成的登录口令（只打印这一次，请立刻记录）："
echo
journalctl -u "$SERVICE" --no-pager -n 200 2>/dev/null | grep -E "已生成登录口令|首次启动|新身份补口令" || \
  warn "日志里没找到口令行。执行 journalctl -u $SERVICE -n 100 查看。"
echo
echo "---------------------------------------------------------------"
echo "下一步（对外提供 HTTPS 访问）："
echo "  1. 改 deploy/linux/nginx-oc-gov.conf 里的域名与证书路径"
echo "  2. cp $DIR/deploy/linux/nginx-oc-gov.conf /etc/nginx/conf.d/oc-gov.conf"
echo "  3. nginx -t && systemctl reload nginx"
echo
echo "常用运维："
echo "  状态  systemctl status $SERVICE"
echo "  日志  journalctl -u $SERVICE -f"
echo "  重启  systemctl restart $SERVICE"
echo "  备份  tar czf /backup/oc-gov-$(date +%F).tar.gz -C $DIR data config/local.env"
echo "---------------------------------------------------------------"
