# brandvault 单机部署（47.103.201.248）

**拓扑**：nginx（443 自签 HTTPS，80→443）→ 127.0.0.1:8080 brandvault（单进程）。数据卷 `/srv/brandvault/data`（SQLite + studio 工作目录）；素材与成片存阿里云 OSS `sparkrise-assets` 桶的 `brandvault/` 前缀下（2026-12-28 起，服务端走内网 endpoint）。

切到 OSS 后先自检（写 / 读 / 签名 URL）：
```bash
docker compose exec -T brandvault docker-entrypoint.sh python -m brandvault_api.admin check --object-key <已存在的 key>
```
注意脚本要经 `docker-entrypoint.sh` 执行，密钥文件才会被读进来。

## 密钥（只在服务器上，不进仓库 / 镜像 / .env）

| 文件 | 内容 | 权限 |
|---|---|---|
| `/etc/brandvault/secrets/brandvault_api_token` | SparkRise 调用用的 Bearer 令牌（`openssl rand -hex 32` 生成） | 0400，属主 10001 |
| `/etc/brandvault/secrets/ark_api_key` | 火山方舟 API Key | 0400，属主 10001 |
| `/etc/brandvault/secrets/oss_access_key_id` | 阿里云 OSS AccessKey ID（**BrandVault 专用 RAM 用户**，不是 SparkRise 那套） | 0400，属主 10001 |
| `/etc/brandvault/secrets/oss_access_key_secret` | 对应 AccessKey Secret | 0400，属主 10001 |
| `/etc/brandvault/tls/server.{crt,key}` | 自签证书（CN/IP=47.103.201.248） | key 0600 |

## 部署 / 升级

```bash
cd /opt/brandvault/deploy/server && cp -n env.example .env
docker compose build && docker compose up -d
curl -sk https://127.0.0.1/healthz
```

代码用 `git archive` 打包上传（只含已跟踪文件，不会带上本地密钥）。

## SparkRise 侧配置

- `SPARKRISE_BRANDVAULT_BASE_URL=https://47.103.201.248`
- D1 凭据 `brandvault_api_token` = 服务器上令牌文件内容（单独线下交付，不走群聊）
- 自签证书：SparkRise 的 httpx 默认校验证书，需把 `server.crt` **追加**进系统 CA 包（不是替换，否则 307 到 OSS 时校验失败），或换正式证书/域名
- 入库用 `source_url`：SparkRise 用 `presign_get_internal` 签 OSS 内网地址即可（本机在 cn-shanghai，内网可达），三个桶的内网 / 公网主机都已在 `BRANDVAULT_URL_SOURCE_HOSTS`
- **成片下载走 307**：`/ai/edits/{id}/video`、`/ai/studio/{id}/video` 会重定向到 OSS 公网签名 URL。SparkRise 必须配 `SPARKRISE_BRANDVAULT_DOWNLOAD_PREFIX=https://sparkrise-assets.oss-cn-shanghai.aliyuncs.com/brandvault/`，否则其客户端会以「未获准的成片下载地址」拒绝
