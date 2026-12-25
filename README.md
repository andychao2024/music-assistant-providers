#### 📖介绍

### 适合国人使用 Music Assistant 最强插件，支持歌手（简介）、专辑、图片、歌词自动补全 

##### 2026.12.25 适配 Music Assistant 2.11 新版插件加载方式（2.11.2 实测通过）
- 普通插件改用官方 `--dev-providers-dir` + `PYTHONDEVMODE=1` 加载，不再把插件目录挂载到 `site-packages`
- `musicbrainz` 魔改版仍保留单独挂载覆盖内置版（dev 模式/社区目录不允许覆盖服务器自带同名 provider）
- 更新下方 docker compose 安装示例；新增插件时需将目录挂载到 `/providers/<domain>`，且目录名与 `manifest.json` 的 `domain` 一致

##### 2026.10.18 洛雪服务端音乐源更新 v1.4.0
- 插件界面中英文自动切换（新增 strings.json 与 zh_CN/zh_TW 翻译）
- 修复浏览页排行榜、广场歌单、红心同步开关无法关闭的问题
- 配置界面英文本地化，登录密码不再明文写入日志

##### 2026.7.31 新增支持箭头音乐APP Subsonic 连接桥接器
- 已测试支持音源 QQ音乐、网易云音乐、MA本地音乐
- 其它音源播放不了欢迎反馈

![新增箭头音乐APP](screenshot/amcfy_music.png)

##### 2026.6.11 更新支持 Music assistant 2.9.X
- Music assistant 已采用 pythone 3.14 更新代码
- 最新 compose 映射路径
- musicbrainz 2.9.x魔改版最小改动
- douban_metadata、netease_metadata 优化代码
  
![更新支持 MA2.9.X](screenshot/MA29x.png)
##### 2026.4.20 新增支持豆瓣元数据

![豆瓣歌手](screenshot/duoban_artists.png)
![豆瓣专辑](screenshot/duoban_albums.png)
##### 网易云音乐演示元数据
![歌手详情](screenshot/artists_demo.png)
![歌手演示](screenshot/artists.png)
![专辑演示](screenshot/albums.png)
![专辑详情](screenshot/album_details.png)
![歌词演示](screenshot/lyrics_demo.png)

#### 🎯插件代码是本人学习Pytone时编写及豆包修正生成的，歌曲元数据来源需要配合云音乐API使用。 插件代码绿色开源，符合Music Assistant插件开发Demo。

- 主要解决国内使用时Music Assistant的UI歌手图片经常获取不了问题
- 本次插件由 musicbrainz魔改版 和 netease_metadata同共使用（也可以独立使用，需要原版musicbrainz正确识别到数据后才能触发插件）
- 为什么要魔改musicbrainz，因为Music Assistant默认先识别这个插件更新元数据信息，又不能禁用此插件。我们国人在使用时会经常遇到网络等各种问题识别不了元数据，从而触发不了其它插件运作。经过源码分析出原因由于元数据在musicbrainz上有各国语言版本出现，对应的简体元数据比较少，所以经常获取不了数据。如果大家有喜欢的歌手或歌曲也可以去平台上补充下。MusicBrainz,开放音乐百科全书,最全的音乐元信息数据库。

### 🏗️ 项目结构

```
main/
├── amcfy_music/    #箭头音乐APP桥接器
├── gd_studio_music/    #GD音乐源
├── lxmusic  #洛雪服务端音乐源
├── musicbrainz/    #魔改版
├── douban_metadata/ #豆瓣元数据
├── netease_metadata/ #元数据补全插件
├── netease_lyrics/     # 歌词插件
└── README.md         # 说明文档
```

### 📚使用教程

> 适用于 Music Assistant **2.11+**（已在 2.11.2 实测）。
> 先将各插件目录放到 `./providers/插件目录名`（目录名需与插件 `manifest.json` 里的 `domain` 一致），再使用下面的 compose 启动。

docker compose 版安装（推荐）

```yaml
services:
  music-assistant-server:
    image: ghcr.nju.edu.cn/music-assistant/server:latest # 南京大学源可替换为beta版本以获取最新测试版
    container_name: music-assistant
    restart: unless-stopped
    # 网络模式必须设置为host，Music Assistant才能正常工作
    network_mode: host
    # MA 2.11 本地插件使用官方 dev 模式加载
    command:
      - --dev-providers-dir
      - /providers
    volumes:
      - ./providers/netease_metadata:/providers/netease_metadata:ro  # 网易元数据
      - ./providers/netease_lyrics:/providers/netease_lyrics:ro  # netease_lyrics
      - ./providers/gd_studio_music:/providers/gd_studio_music:ro  # GD_Studio_music
      - ./providers/douban_metadata:/providers/douban_metadata:ro  # 豆瓣元数据
      - ./providers/amcfy_music:/providers/amcfy_music:ro  # 箭头音乐APP桥接器
      - ./providers/lxmusic:/providers/lxmusic:ro  # 洛雪服务端音乐源
      # musicbrainz 是魔改的官方内置 provider，dev 模式不允许同名覆盖，保留挂载覆盖内置版
      - ./providers/musicbrainz:/app/venv/lib/python3.14/site-packages/music_assistant/providers/musicbrainz  # musicbrainz魔改版
      - ./data:/data # 数据持久化
      - /你的音乐存放目录:/music  # 挂载本地音乐目录
    cap_add:
      - SYS_ADMIN
      - DAC_READ_SEARCH
    security_opt:
      - apparmor:unconfined
    environment:
      # --dev-providers-dir 只在 Python dev 模式下生效
      - PYTHONDEVMODE=1
      # 日志级别配置，默认值为info，可选值：critical、error、warning、info、debug
      - LOG_LEVEL=info
      - TZ=Asia/Shanghai
```

> 如果仍在使用 Music Assistant 2.10.x 或更早版本，请继续使用旧版挂载方式：将每个插件目录挂载到 `/app/venv/lib/python3.14/site-packages/music_assistant/providers/<插件目录名>`（不需要 `command` 和 `PYTHONDEVMODE`）。


home-assistant 加载项使用教程
https://github.com/neqq3/ma_custom_loader


###  :tw-26a0: 提醒
本插件需要依赖网易云音乐 API Enhanced,请自行部署
https://gitee.com/a1_panda/api-enhanced

docker compose 部署云音乐API

```
services:
  ncm-api:
    container_name: ncm-api
    image: moefurina/ncm-api:latest
    ports:
      - "3003:3000"
    restart: always
    user: root
    environment:
      - TZ=Asia/Shanghai
    network_mode: bridge 
```

##### 感谢群友提供的插件思路
[https://github.com/hjy1728/mass-lxmusic-provider](https://github.com/hjy1728/mass-lxmusic-provider)
##### 现已支持洛雪服务端接入音乐源
[https://github.com/xcq0607/lxserver](https://github.com/xcq0607/lxserver)
##### 洛雪服务端 docker compose 版安装（推荐）
```
version: '3'
services:
  lx-sync-server:
    image: xcq0607/lxserver:latest
    container_name: lx-sync-server
    restart: unless-stopped
    ports:
      - "9527:9527"
    volumes:
      - ./data:/server/data
      - ./logs:/server/logs
      - ./cache:/server/cache
      - ./music:/server/music
    environment:
      - NODE_ENV=production
      # - FRONTEND_PASSWORD=123456
      # - ENABLE_WEBPLAYER_AUTH=true
      # - WEBPLAYER_PASSWORD=yourpassword
      # - ADMIN_PATH=/music
      # - PLAYER_PATH=/
```

###  :speech_balloon: 参与贡献

欢迎所有形式的贡献，包括但不限于：
1. 🐛 提交 Bug 报告
2. 💡 提出新功能建议
3. 📝 改进文档
4. 🔧 提交代码修复或新功能

###   ⚠️ 免责声明
本项目仅供学习和研究使用，使用本项目所产生的一切后果由使用者自行承担。请遵守相关法律法规，不得用于非法用途。

如果这个插件对你有帮助，欢迎点一个 Star ⭐ 
欢迎加入群一起交流

![输入图片说明](screenshot/wechat.jpg)
