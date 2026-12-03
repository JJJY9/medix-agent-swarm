# 部署与访问保护

> 启动参数、局域网暴露与反向代理的完整说明。

## 启动参数与访问保护

常用参数：

```bash
python api_server.py --port 8080          # 换端口
python api_server.py --host 0.0.0.0       # 允许局域网访问（需设置 MEDIX_ACCESS_TOKEN）
python api_server.py --reload             # 开发模式，改代码自动重载
```

> 用 `--host 0.0.0.0` 暴露到局域网时，**必须**同时设置 `MEDIX_ACCESS_TOKEN`：未设置令牌时服务会拒绝启动，避免同网段任何设备无凭证读取全部问诊与影像、或调用删除接口。确实在完全可信的内网使用时，可以加 `--allow-insecure-lan`（或设置 `MEDIX_ALLOW_INSECURE_LAN=1`）显式放行，启动时会打印醒目警告。该限制对所有启动方式生效：即使用 `uvicorn api_server:app --host 0.0.0.0` 或 gunicorn 直接启动，未设置令牌时的非本机 API 请求也会被 403 拒绝（`MEDIX_ALLOW_INSECURE_LAN=1` 同样放行）。设置令牌后除 `/api/status` 外的所有 API 都需要令牌：浏览器首次打开会提示输入，命令行请求可带 `X-Medix-Token` 请求头（也支持 `Authorization: Bearer`）。为了不把令牌写进访问日志，不再支持 `?token=` 查询参数。
>
> 服务会校验 Host 头以防 DNS rebinding：IP 地址与 `localhost` 默认允许（`testserver` 仅对测试客户端放行）；如需通过局域网域名访问，请设置 `MEDIX_ALLOWED_HOSTS=medix.local`（逗号分隔多个域名）。
>
> 未设置访问令牌时，无令牌兜底只信任真正的本机界面：要求 TCP 对端是回环地址，**并且** Host 为 `localhost`/回环 IP。同机反向代理若保留浏览器的局域网 Host（如 `proxy_set_header Host $http_host;`），转发来的局域网请求会按远程来源返回 403；但代理把 Host 改写为回环上游地址时（如 nginx 默认 `$proxy_host`），请求与服务端本机请求在 HTTP 层无法区分，因此「同机反代 + 无令牌」的部署必须设置 `MEDIX_ACCESS_TOKEN`（或在完全可信的内网显式设置 `MEDIX_ALLOW_INSECURE_LAN=1`）。Host 头由客户端完全控制，**不是认证凭证**：脚本客户端可以自选 `Host: localhost`，这条检查只能拦住如实发送局域网 Host 的浏览器，不能替代访问令牌。启动时会打印对应提示。
>
> 注意：绑定 `127.0.0.1` 不能防护端口转发。使用 `ssh -R`、socat、frp 等透明 TCP 隧道把服务暴露出去时，请求不会携带任何代理头，服务端无法与真正的本机请求区分；任何隧道外露前都必须设置 `MEDIX_ACCESS_TOKEN`；回环来源的错误令牌同样按独立桶限流（100 次/5 分钟），隧道外无法无限在线猜解。经本机反向代理访问时，携带 `X-Forwarded-For` / `X-Real-IP` / `Forwarded` 的请求默认按远程处理；确需按代理头里的真实客户端地址判定本机，请设置 `MEDIX_TRUST_PROXY_HEADERS=1`，并确保代理用 `$remote_addr` 覆盖 `X-Forwarded-For`（如 nginx `proxy_set_header X-Forwarded-For $remote_addr;`），同时保留 Host 端口（如 `proxy_set_header Host $http_host;`；若用 `$host` 去掉非默认端口，浏览器同源写请求会被拒绝）。只设置 `X-Forwarded-Proto` 等头而不提供客户端地址的代理，会被视为远程请求（未设置令牌时返回 403）。信任模型按**单跳**本机反向代理设计：多级本机代理（如 tailscale serve/Caddy → nginx → 应用）时，请显式设置 `MEDIX_TRUST_PROXY_HEADERS=1`，并由**最后一跳**用 `proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;` 追加真实地址，否则远程客户端会被当作本机；这类部署必须设置 `MEDIX_ACCESS_TOKEN`。应用启动时会关闭 uvicorn 的 `proxy_headers`；若用 `uvicorn api_server:app` 或 gunicorn 直接托管，请加 `--no-proxy-headers`（gunicorn 设置 `FORWARDED_ALLOW_IPS=''`），让代理头信任只由 `MEDIX_TRUST_PROXY_HEADERS` 决定；uvicorn 默认会信任本机代理转发的 X-Forwarded-For 并改写 request.client，启动日志会提示这一要求，用 `python api_server.py` 启动时可设 `MEDIX_SERVER_PROXY_HEADERS_DISABLED=1` 关闭提示。未开启该开关时，代理提供的 `X-Forwarded-For`/`X-Real-IP` 不会用于令牌失败限流分桶（带转发头的请求不按其声称的地址分桶：同机代理来源落入 fail-closed 共享桶，远程直连按真实 TCP 对端计数，伪造地址不能轮换限流键），恶意请求可能短暂锁定共享来源；请开启开关并由代理覆盖/追加真实地址，同时不要透传客户端自带的矛盾地址头。**地址头归属必须显式声明**：开启开关后还需设置 `MEDIX_PROXY_CLIENT_IP_HEADER` 为代理真正覆盖/追加的头名（`x-forwarded-for`、`x-real-ip` 或 `forwarded`）；未设置时默认 `none`，不采信任何客户端自带的地址头（代理转发来的请求按远程处理，未设令牌时返回 403）。代理不提供客户端地址头时同样保持默认 `none` 即可。**反向代理与本机不在同一回环地址时**（Docker 网桥、跨机反代/LB），请用 `MEDIX_TRUSTED_PROXY_ADDRS` 显式声明代理对端地址（逗号分隔，如 `172.18.0.1`）；未声明的对端一律按直连客户端处理，伪造 `X-Forwarded-*` 不会跳过令牌失败预锁定。共享限流桶只对「本机或已声明的代理对端 + 请求未带可解析地址头」生效，其它来源按自身地址计数。受信代理请求只有在显式设置 `MEDIX_PROXY_SINGLE_HOP=1`（声明最后一跳代理总是覆盖/追加真实地址）且地址头最右项可解析时，才按该地址做令牌比较前预锁定、按真实客户端地址分桶或判定为本机请求；只有一个元素并不证明代理覆盖过头（透传代理可能把客户端自带的头原样转发），未声明时单元素与多元素一样按客户端可影响处理；地址头含多个元素（多级代理时最右项可能是上一跳共享地址）、最右项是信任跳或无法解析时不做预锁定，改为对同一来源键做 0.2 秒串行闸门：并发请求按序比较令牌、相邻比较至少间隔 0.2 秒，无并发时正确令牌不被额外延迟；单来源最多占用 32 个槽位（只对可证明的真实客户端地址分槽；地址不可证明时不分单源槽位、只保留总队列上限——「一台设备占满自己的槽位不会让全家被 429」这一隔离保证仅在设置 MEDIX_PROXY_CLIENT_IP_HEADER 且代理按 MEDIX_PROXY_SINGLE_HOP=1 覆盖/追加真实地址时成立，来源无法归属时请在代理层用 limit_conn/limit_req 限制单客户端并发）、总队列 64 个在途，超出时返回 429，避免闸门被洪泛占满。携带正确令牌的请求首次经一次闸门内的完整比较后签发 5 分钟进程内凭证，随后凭该凭证直通闸门、不占槽位，也不会被失败桶退避拖慢；预锁定期间不做任何裸令牌比较，未持凭证的正确令牌同样返回 429（避免锁定后按请求速率全速在线猜解）；失败桶已满时错误令牌先释放闸门再退避（最多 5 秒）并直接返回 429；IPv6 来源按 /64 聚合失败计数，另有不按前缀分桶的全局预算（60 次/5 分钟），防止轮换 /64 地址成倍放大在线猜解。如确认部署是单跳且代理总是覆盖/追加真实地址，可设置 `MEDIX_PROXY_SINGLE_HOP=1` 恢复对最右元素的预锁定。

### 服务端环境变量

以下变量都可以写在 `.env` 中，未设置时使用括号内默认值：

| 变量 | 说明 |
| --- | --- |
| `MEDIX_API_KEY` / `MEDIX_BASE_URL` / `MEDIX_MODEL` | 覆盖 LLM 的密钥、地址与模型名（默认取 `config.py`） |
| `MEDIX_ACCESS_TOKEN` | 访问令牌；设置后所有 API 需要 `Authorization: Bearer <token>`（默认关闭） |
| `MEDIX_ALLOWED_HOSTS` | 允许的 Host 域名（逗号分隔）；IP 地址与 localhost 默认允许（默认空） |
| `MEDIX_TRUST_PROXY_HEADERS` | 设为 `1` 时信任本机反向代理带来的客户端地址头；默认关闭（见访问保护说明） |
| `MEDIX_PROXY_CLIENT_IP_HEADER` | 代理实际覆盖/追加的地址头名（`x-forwarded-for` / `x-real-ip` / `forwarded`）；默认 `none` 不采信任何客户端自带地址头 |
| `MEDIX_TRUSTED_PROXY_ADDRS` | 非 loopback 反向代理的对端地址（逗号分隔）；声明后该对端的无地址头请求按共享限流桶处理 |
| `MEDIX_PROXY_SINGLE_HOP` | 设为 `1` 声明「最后一跳代理覆盖/追加真实客户端地址」，允许对多元素地址头的最右项做令牌失败预锁定（默认关闭） |
| `MEDIX_LOG_LEVEL` | 服务日志级别（默认 `INFO`）；调试可设为 `DEBUG` |
| `MEDIX_RATE_LIMIT` | 每个客户端每分钟会诊请求上限（默认 30，`0` 表示关闭；令牌模式下按令牌+客户端地址计） |
| `MEDIX_TIMEOUT` | 模型请求超时秒数（默认 60） |
| `MEDIX_DISABLE_WEB_SEARCH` | 设为 `1` 关闭深度研究的第三方网络搜索（默认启用） |
| `MEDIX_MEM0_LEGACY_CLEANUP` | 设为 `1` 时允许删除旧版本写入的明文命名空间（会把档案名/原始会话 ID 发送给 Mem0）；默认关闭 |
| `MEDIX_MONTHLY_TOKEN_BUDGET` | 每月 Token 预算（默认 0，不启用） |
| `MEDIX_PRICE_INPUT` / `MEDIX_PRICE_OUTPUT` / `MEDIX_CURRENCY` | 每百万 Token 价格与货币符号，用于费用展示 |
| `MEDIX_SESSION_DB` | SQLite 会话数据库路径（默认 `data/sessions.db`） |
| `MEDIX_AUTO_ARCHIVE_DAYS` | 超过 N 天未更新的会话自动归档（默认 0，关闭） |
| `MEDIX_AUTO_BACKUP_HOURS` / `MEDIX_BACKUP_KEEP` / `MEDIX_BACKUP_DIR` | 自动备份间隔、保留份数与目录（默认关闭 / 7 / `data/backups`） |
