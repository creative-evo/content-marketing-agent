#!/bin/sh
# 数据目录必须可写：bind mount 的宿主目录属主不是 uid 10001 时，提前给出明确报错
set -e
if ! touch /data/.write-test 2>/dev/null; then
  echo "ERROR: /data 不可写（当前 uid $(id -u)）。宿主机执行：chown -R 10001:10001 <挂载目录>，或改用具名卷 -v brandvault-data:/data" >&2
  exit 1
fi
rm -f /data/.write-test

# 令牌可从只读挂载文件读（SparkRise 部署规则：Secret 不写进 ENV / .env）。
# 同时设置 BRANDVAULT_API_TOKEN 与 *_FILE 视为配置冲突，直接失败而不是猜用哪个。
if [ -n "${BRANDVAULT_API_TOKEN_FILE:-}" ]; then
  if [ -n "${BRANDVAULT_API_TOKEN:-}" ]; then
    echo "ERROR: BRANDVAULT_API_TOKEN 与 BRANDVAULT_API_TOKEN_FILE 只能设置一个" >&2
    exit 1
  fi
  if [ ! -r "$BRANDVAULT_API_TOKEN_FILE" ]; then
    echo "ERROR: 令牌文件不可读：BRANDVAULT_API_TOKEN_FILE" >&2
    exit 1
  fi
  BRANDVAULT_API_TOKEN="$(tr -d '\r\n' < "$BRANDVAULT_API_TOKEN_FILE")"
  if [ -z "$BRANDVAULT_API_TOKEN" ]; then
    echo "ERROR: 令牌文件为空" >&2
    exit 1
  fi
  export BRANDVAULT_API_TOKEN
  unset BRANDVAULT_API_TOKEN_FILE
fi

# OSS 凭据同样从只读挂载文件读（不进 ENV / .env）
if [ -n "${OSS_ACCESS_KEY_ID_FILE:-}" ]; then
  if [ -n "${OSS_ACCESS_KEY_ID:-}" ]; then
    echo "ERROR: OSS_ACCESS_KEY_ID 与 OSS_ACCESS_KEY_ID_FILE 只能设置一个" >&2
    exit 1
  fi
  if [ ! -r "$OSS_ACCESS_KEY_ID_FILE" ]; then
    echo "ERROR: 密钥文件不可读：OSS_ACCESS_KEY_ID_FILE" >&2
    exit 1
  fi
  OSS_ACCESS_KEY_ID="$(tr -d '\r\n' < "$OSS_ACCESS_KEY_ID_FILE")"
  if [ -z "$OSS_ACCESS_KEY_ID" ]; then
    echo "ERROR: 密钥文件为空：OSS_ACCESS_KEY_ID_FILE" >&2
    exit 1
  fi
  export OSS_ACCESS_KEY_ID
  unset OSS_ACCESS_KEY_ID_FILE
fi
if [ -n "${OSS_ACCESS_KEY_SECRET_FILE:-}" ]; then
  if [ -n "${OSS_ACCESS_KEY_SECRET:-}" ]; then
    echo "ERROR: OSS_ACCESS_KEY_SECRET 与 OSS_ACCESS_KEY_SECRET_FILE 只能设置一个" >&2
    exit 1
  fi
  if [ ! -r "$OSS_ACCESS_KEY_SECRET_FILE" ]; then
    echo "ERROR: 密钥文件不可读：OSS_ACCESS_KEY_SECRET_FILE" >&2
    exit 1
  fi
  OSS_ACCESS_KEY_SECRET="$(tr -d '\r\n' < "$OSS_ACCESS_KEY_SECRET_FILE")"
  if [ -z "$OSS_ACCESS_KEY_SECRET" ]; then
    echo "ERROR: 密钥文件为空：OSS_ACCESS_KEY_SECRET_FILE" >&2
    exit 1
  fi
  export OSS_ACCESS_KEY_SECRET
  unset OSS_ACCESS_KEY_SECRET_FILE
fi
exec "$@"
