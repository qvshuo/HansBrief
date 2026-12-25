<p align="center">
  <img src="assets/logo.png" alt="HansBrief logo" width="120">
</p>

# HansBrief

基于 RSS 订阅生成 AI 日报。

### 快速开始

```shell
git clone https://github.com/qvshuo/HansBrief.git --depth=1
cd HansBrief
cp docker-compose.example.yml docker-compose.yml
docker compose up -d --build
```

打开 `http://127.0.0.1:5835`，在「订阅」添加订阅源或导入 OPML，在「设置」填写模型信息，即可生成日报。

查看日志：

```shell
docker compose logs -f
```

### 更新

```shell
git pull --ff-only
docker compose up -d --build
```
