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

每个订阅源首次刷新成功时，最多收录最新的 5 篇符合条件的文章。后续刷新不受此数量限制，也不会补收首次跳过的旧文章。

日报最多详写 4 条重点，其余新闻以简讯呈现。同一事件的报道、同一版本的多项更新或同一来源的零散图卡可以合并阅读，每篇原文仍可单独查看。你可以在「设置」中填写日报排除规则，被排除的文章仍可在「文章」中查看。稿件较多时会分批调用模型，耗时和费用也会增加。

查看日志：

```shell
docker compose logs -f
```

### 备份

在项目目录中运行以下命令，备份订阅、文章和日报。每次备份会生成一个带时间戳的文件。

```shell
docker compose exec hansbrief uv run --no-sync python -m hansbrief backup "/app/data/backup-$(date +%Y%m%d-%H%M%S).db"
```

将 `data/` 下生成的备份文件与 `data/config.json` 一起保存到安全位置。配置文件包含 API 密钥，请勿公开分享。

### 更新

建议先备份，再在项目目录中运行以下命令。服务会使用现有数据重新启动。

```shell
git pull --ff-only
docker compose up -d --build
```
