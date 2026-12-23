<p align="center">
  <img src="assets/logo.png" alt="HansBrief logo" width="120">
</p>

# HansBrief

基于 RSS 订阅生成 AI 日报。

### 快速开始

克隆项目：

```shell
git clone https://github.com/qvshuo/HansBrief.git --depth=1
cd HansBrief
```

复制 Compose 示例文件：

```shell
cp docker-compose.example.yml docker-compose.yml
```

启动服务：

```shell
docker compose up -d --build
```

打开 `http://127.0.0.1:5835`，在「订阅」添加订阅源或导入 OPML，在「设置」填写模型信息，即可生成你的第一期 AI 日报。

查看日志：

```shell
docker compose logs -f
```

重新构建：

```shell
docker compose build --no-cache
```
