# brandvault 单机部署（47.103.201.248）

**拓扑**：nginx（443 自签 HTTPS，80→443）→ 127.0.0.1:8080 brandvault（单进程）。数据卷 `/srv/brandvault/data`（SQLite + 对象 + studio 工作目录）。

## 密钥（只在服务器上，不进仓库 / 镜像 / .env）

| 文件 | 内容 | 权限 |
|---|---|---|
| `/etc/brandvault/secrets/brandvault_api_token` | SparkRise 调用用的 Bearer 令牌（`openssl rand -hex 32` 生成） | 0400，属主 10001 |
| `/etc/brandvault/secrets/ark_api_key` | 火山方舟 API Key | 0400，属主 10001 |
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
- 自签证书：SparkRise 的 httpx 默认校验证书，需把 `server.crt` 加入信任或换正式证书/域名
- 入库用 `source_url`：SparkRise 现在给的是**内网** MinIO 预签名地址，跨机时 brandvault 访问不到；需改成公网可达的预签名地址并把主机加进 `BRANDVAULT_URL_SOURCE_HOSTS`
