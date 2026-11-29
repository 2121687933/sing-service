# sing-service

唱歌服务。给它一个歌名，它把歌搜出来、截一段、分离人声、换成你指定的音色、混回去，返回一段 mp3。

配合 [astrbot_plugin_sing](https://github.com/2121687933/astrbot_plugin_sing) 使用，机器人就能 `/点歌 晴天`。

## 它做什么

```
歌名 → 网易云搜歌 → 下载 320k mp3 → ffmpeg 截 40 秒 → BS-RoFormer 分离人声
     → rvc-next 换成目标音色 → ffmpeg 混回伴奏 → 128k mp3
```

整条链路第一次要 80 秒左右，之后命中缓存就是秒回。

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

## 接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/health` | 健康检查，返回 rvc/ffmpeg 是否可用、缓存数量 |
| GET | `/search?name=晴天&limit=12` | 搜歌，返回候选列表和 `picked`（猜你想要的那个） |
| POST | `/sing?name=晴天&seconds=40&ratio=0.3&pitch=0&voice=xilian` | 直接返回 mp3 文件 |

参数：

- `seconds` 唱多久，5–180，默认 40
- `ratio` 从整首歌的哪个位置开始唱，0–1，默认 0.3（避开前奏）
- `pitch` 升降调，−24 到 +24，默认 0。男声原曲换女声一般给 +12
- `voice` 音色 id，对应 rvc-next 里装的模型名
- `refresh=true` 忽略缓存重新生成

## 关于音源

只用网易云的公开接口。有些歌（尤其版权在别家的）搜不到原唱，会拿到翻唱版本——翻唱一样是完整人声+伴奏，翻出来效果没差。

## 缓存

同一组参数出来的结果会存进 `cache/`，最多留 200 首，超了淘汰最早的。`work/` 是中间文件，每次跑完自己清。

## 许可

MIT
