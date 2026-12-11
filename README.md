# 档案正反卷 TIFF 收卷与合卷网页

一册档案的正反面分两次扫描，补扫的背面页排在卷尾，直接按文件页序交错会配错纸。
本应用提供两套入口：

1. **`/merge`（保留）**：一次上传正面卷、背面卷两个经典 TIFF 并逐页填纸号，
   即时合卷下载。适合两卷齐备的直接合卷。
2. **持久收卷工作台 `/archive`**：厚册分批送扫、废面单面补扫的场景。
   每批只传一个面（正面或背面）与逐页纸号，服务端持久保存；“同号同面”
   重传只替换该面并保留对侧。所有纸面配齐后可**封存定版**，
   定版按纸号升序、先正后背导出；后续补交换面不会改动旧版。
   作废旧版后可**在线回收**在编面与有效版都不再引用的数据。

## 收卷工作流

```
POST /archive/batch      multipart: side=front|back, numbers=逐页纸号, tiff_file=本批 TIFF
POST /archive/seal       按纸号升序、先正后背封存为新版本（缺面时报错）
GET  /versions           有效版本列表
GET  /versions/download?version=v000001
POST /versions/invalidate   version=v000001
POST /archive/recycle    删除在编面与有效版均不引用的数据
GET  /archive/state      在编面配齐情况（也可直接浏览 /archive）
```

### 收卷保证

- 每个批次是一个**原子提交**：条带先落为不可变对象，再原子写入批次索引；
  只有索引出现后该批才算“已确认”。
- **同号同面**重传只换该面，另一面保留；**批内重号**、纸号条数与本批页数
  不符、坏字节序/魔数、IFD 成环、条带越界、文件截断时**整批退回**并报错，
  已收纸面完全不动。
- **强停/重启**：所有元数据先写临时文件、`fsync` 后原子改名；启动时清理
  `.tmp-*` 断尾、上传暂存与无法解析的半写批次。连续重启只认已确认结果，
  半途写入不生效。
- 页面列出配齐情况与缺面纸号；**配齐（非空且无缺面）才能封存**，否则报缺面。

### 定版与发行

- 封存时按**纸号升序、每张纸先正面后背面**固定逐页对象引用与 TIFF 布局。
- 条带只被引用、不复制；对象名是条带字节的 SHA-256，**导出的条带原始字节
  与封存时一致**。
- 后续补交换面只影响下次封存；旧版本的清单与对象引用不变，下载字节不变。

### 在线回收

- 作废版本后，该版本不再计入引用；回收删除**在编面与有效版均不引用**的
  条带对象，并清掉被取代的历史批次索引。
- 回收**不阻塞收卷与封存**；下载开始时固定版本引用，回收不会删除在途
  下载所需的条带，**在途下载仍能完整收完原卷**。

## 输入约定（每个批次 / 合卷卷）

- 每页**一条带**的 8 位灰度经典 TIFF（Classic TIFF，魔数 42，32 位偏移）；
- 条带未压缩（compression=1）或 PackBits（compression=32773）；
- 批次之间、两卷之间可以使用不同字节序（II 小端 / MM 大端），成品统一小端；
- 只搬运条带**原始字节**（64 KiB 分块流式拷贝，不解压、不重编码），
  成品每页像素与条带字节和源页逐字节一致。

## 快速开始（Docker Compose）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000          合卷
#            http://localhost:8000/archive   收卷工作台
#            http://localhost:8000/versions  有效版本
```

`docker-compose.yml` 把 `ARCHIVE_DIR=/data/archive` 挂到命名卷
`archive-data`，容器重启后已确认的收卷与版本仍在。停止服务：

```bash
docker compose down          # 保留数据卷
docker compose down -v       # 连数据卷一起删除（不可恢复）
```

可调环境变量：`PORT`（默认 8000）、`MAX_UPLOAD_MIB`（默认 384）、
`ARCHIVE_DIR`（默认 `/data/archive`）、`DEBUG`（默认 0）。

## 不用 Docker，直接运行

仅需 Python 3.11+ 标准库，无第三方依赖：

```bash
ARCHIVE_DIR=/var/lib/tiff-archive python -m app.server
PORT=8011 MAX_UPLOAD_MIB=384 python -m app.server
```

健康检查：`GET /healthz` 返回 `ok`。

## 目录结构

```
app/
  tiff.py      经典 TIFF 目录流式解析与严格结构校验（不读像素）
  merger.py    纸号核对、合卷计划、条带原样流式拷贝与成品写出
  archive.py   持久收卷、封存定版、版本发行、在线回收与崩溃恢复
  routes.py    收卷工作台 / 版本页的 HTML 与接口分派
  server.py    标准库 HTTP 服务 + 固定小缓冲 multipart 流式解析
tools/
  generate_sample.py             生成 128 MiB 合卷样例、收卷样例与坏档
  e2e_check.py                   /merge 的端到端校验
  archive_check.py               收卷/封存/回收端到端校验
  archive_restart_check.py       强停/重启一致性校验
  verify_merged.py               成品逐页条带字节 SHA-256 流式比对
  measure_rss.py                 128 MiB 合卷峰值 RSS 增量
  measure_archive_rss.py         收卷/封存/下载/回收全流程峰值 RSS 增量
tests/
  test_tiff.py                   解析/校验/合卷单元测试
  test_archive.py                收卷/封存/回收/恢复单元测试
```

## 内存设计与实测

所有大文件路径都是流式的，服务进程任何时刻都不持有整页像素：

1. multipart 上传在边界状态机里以 64 KiB 缓冲边解析边写临时文件；
2. TIFF 解析只读取头部/IFD/标签标量，条带内容完全不读；
3. 合卷与收卷入库都按 64 KiB 块拷贝；下载按 64 KiB 块回传；
4. 收卷索引只保存小标量与摘要，进程内存与档案总量无关。

异序 128 MiB 合卷样例实测：

```
空闲 RSS 基线：约 21.7 MiB
处理期峰值 RSS：约 22.1 MiB
峰值 − 空闲基线：约 0.41 MiB（预算 32 MiB）
```

收卷全流程实测（64 MiB 样卷 + 8 个 8 MiB 单面批 × 6 轮 + 6 版封存 +
逐版下载 + 作废 4 版 + 回收）：

```
空闲 RSS 基线：约 21.5 MiB
全流程峰值 RSS：约 22.1 MiB
峰值 − 空闲基线：约 0.63 MiB（预算 32 MiB）
数据目录占用：约 72 MiB（预算 96 MiB）
```

复现：

```bash
python tools/generate_sample.py --mode full --out /tmp/sample128
python tools/measure_rss.py --sample-dir /tmp/sample128 --port 8020
python tools/verify_merged.py --merged /tmp/sample128/merged.tif \
    --front /tmp/sample128/front.tif --back /tmp/sample128/back.tif \
    --manifest /tmp/sample128/manifest.json

python tools/generate_sample.py --mode archive --out /tmp/sample_arch
python tools/measure_archive_rss.py --sample-dir /tmp/sample_arch --port 8030
```

## 样例说明

`generate_sample.py --mode archive` 生成验收样例：

- `volume/front.tif`、`back.tif`：32 张纸正/背面各 32 页、每页 1 MiB，
  合计 **64 MiB**；背面卷大端且固定洗牌纸序；
- `rescan/batch-01..08.tif`：**8 个单面批**，每批 8 页 × 1 MiB，
  共 **64 次 1 MiB 页重扫**；部分纸面被多批重传；
- `swap/`：定版后的补交换面批；
- `broken/`：**断尾/坏样**（截断、坏魔数、条带越界、IFD 成环）。

`--mode full` 仍生成原有的 128 MiB 合卷样例；`tiny`、`packbits`、`bad`
用于小样与坏档。

## 测试

```bash
python tests/test_tiff.py          # 解析、坏档、纸号规则、合卷字节一致性
python tests/test_archive.py       # 收卷原子性、缺面、封存、作废、回收、恢复

# 端到端（先启动服务）：
python tools/e2e_check.py --base-url http://127.0.0.1:8000 \
    --front /tmp/smoke/front.tif --back /tmp/smoke/back.tif \
    --manifest /tmp/smoke/manifest.json --bad-dir /tmp/smoke/bad
python tools/archive_check.py --base-url http://127.0.0.1:8000 \
    --sample-dir /tmp/sample_arch --archive-dir /var/lib/tiff-archive
python tools/archive_restart_check.py --work-dir /tmp/restart_check
```
