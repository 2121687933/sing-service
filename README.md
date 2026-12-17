# sing-service

唱歌服务。给它一个歌名，它把歌搜出来、自动找副歌（高潮）段截取、分离人声、换成你指定的音色、混回去，返回一段 mp3。

配合 [astrbot_plugin_sing](https://github.com/2121687933/astrbot_plugin_sing) 使用，机器人就能「唱一首晴天」点歌。

## 它做什么

```
歌名 → 多平台聚合搜歌 → 下载 320k mp3 → 解码响度包络找副歌（长度动态） → BS-RoFormer 分离人声
     → rvc-next 换成目标音色 → ffmpeg 混回伴奏 → 128k mp3
```

默认开启自动副歌：不指定片段时，服务端用 8kHz 能量包络找全曲最像副歌的连续段，副歌多长就唱多长（默认上限 120 秒，可在请求里用 `max_seconds` 调），不再固定 40 秒。显式传 `start` / `seconds` 或关闭 `chorus` 才走固定片段。传 `full=true` 则从歌头唱到歌尾（最长 10 分钟）。整条链路第一次要 80 秒左右，之后命中缓存就是秒回。

## 为什么单独做成一个服务

RVC 推理要显卡。AstrBot 常年跑在没显卡的服务器上，所以把重活留在有卡的机器，插件那边只发 HTTP 请求。

## 依赖

- Python 3.10+
- ffmpeg / ffprobe 在 PATH 里
- [rvc-next](https://github.com/RVC-Project/Retrieval-based-Voice-Conversion-WebUI) 的 venv，里面已经装好 HuBERT、RMVPE 和你要用的音色模型
- 可选但强烈建议：一张 NVIDIA 显卡（纯 CPU 也能跑，就是慢十倍）

## 跑起来

```bash
pip install -r requirements.txt

# 指向你的 rvc-next 安装目录（默认是发布包里那个路径）
export SING_RVC_DIR=/path/to/rvc-package

uvicorn app:app --host 127.0.0.1 --port 9881
```

环境变量：

| 变量 | 说明 |
| --- | --- |
| `SING_RVC_DIR` | rvc-next 的安装目录（里面要有 `runtime/.venv/Scripts/rvc-next.exe` 或对应路径） |
| `SING_FFMPEG` | ffmpeg 路径，默认用 PATH 里的 |
| `SING_FFPROBE` | ffprobe 路径，默认用 PATH 里的 |
| `SING_PYTHON` | 只给 `scripts/start-service.ps1` 用：指定跑 uvicorn 的 python |

### Windows 上开机自启

```text
启动唱歌服务.bat                  手动起（幂等，已经在跑就跳过）
停止唱歌服务.bat                  停（只杀 9881 上的那个 uvicorn）
scripts\start-service.ps1         实际干活：探活 → 后台拉 uvicorn → 等 /health
scripts\start-service.vbs         静默启动壳（定时任务用，无黑框）
```

定时任务 `Sing-Service`（AtLogOn，最高权限）调用 `scripts/start-service.vbs`，
和 `TTS-RVC-Tunnel`（SSH 反向隧道）配套：**隧道会自己重连，本机服务不会，
所以服务必须有自启，否则重启后插件只会拿到 `Server disconnected`。**

> 注意：`.vbs` 必须存成 UTF-16LE；存成 UTF-8（带 BOM）时 `wscript.exe` 会报
> 「无效字符」并退出码 1。

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查，返回 rvc/ffmpeg 是否可用、缓存数量 |
| GET | `/search?name=晴天&limit=12` | 搜歌，返回候选列表和 `picked`（猜你想要的那个） |
| POST | `/sing?name=晴天&chorus=true&max_seconds=120&pitch=0&voice=xilian` | 直接返回 mp3 文件 |

参数：

- `full=true` 唱整首：从开头切到歌尾，最长 10 分钟（`FULL_MAX_SECONDS = 600`）；响应头 `X-Clip-Mode: full`
- `chorus=true` 自动找副歌（高潮）段，走动态长度；响应头 `X-Clip-Start`、`X-Clip-Seconds`、`X-Clip-Mode` 给出实际片段起点、秒数和模式（`chorus` / `fixed` / `full`）
- `max_seconds` 自动副歌最长唱多久，10–180，默认 120
- `seconds` 固定片段唱多久，5–180，默认 40（`chorus=false` 或给了 `start` 时生效）
- `ratio` 固定片段从整首歌的哪个位置开始唱，0–1，默认 0.3（避开前奏）
- `start` 固定片段的绝对起点（秒），给了它就不看 `ratio`
- `pitch` 升降调，−24 到 +24，默认 0。男声原曲换女声一般给 +12
- `voice` 音色 id，对应 rvc-next 里装的模型名
- `refresh=true` 忽略缓存重新生成

## 关于音源

支持五个源：网易云、JOOX、酷我、酷狗、汽水音乐（`qishui`）。`music-api.gdstudio.xyz` 只认网易云 / JOOX；酷我、酷狗、汽水走各自的公开接口。

- 汽水音乐没有公开的官方搜索（`/luna/*` 需要签名），搜歌走公开目录接口，结果多为翻唱、纯音等 UGC 内容，不一定有原唱；
- 汽水音频地址走免签名的 H5 SEO 接口，失败时退回分享页的试听片段；
- 公开接口会限流，遇到 429/5xx 会自动退避重试；某个源不可用时会自动跳过，不影响其他源。

## 限流与重试

接口和 CDN 对突发请求很敏感，直接连点几次会收到 `HTTP 429 Too Many Requests`。服务里做了三层防护：

- 出口请求遇到 429/5xx 自动退避重试 3 次（服务端给了 `Retry-After` 就按它等）；
- 搜索结果缓存 10 分钟、直链缓存 5 分钟，插件的 `/search` 和随后的 `/sing` 只打一次接口；
- 重试仍失败时返回 `503`，detail 是「音乐接口被限流了，过一会儿再点一次（歌名不用换）」，不再是英文报错。

直链过期（403/404）会丢掉缓存并重新解析一次再下，仍失败才报「音源链接失效了，再点一次就好」。

排查时看 `logs/sing-9881.out.log` 里的 `[music] ...` 行，能看到是哪一步、哪个源、第几次重试失败。

## 缓存

同一组参数出来的结果会存进 `cache/`，最多留 200 首，超了淘汰最早的。`work/` 是中间文件，每次跑完自己清。

## 许可

MIT
