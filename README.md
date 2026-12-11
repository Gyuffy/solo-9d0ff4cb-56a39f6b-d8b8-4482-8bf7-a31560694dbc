# 档案正反卷 TIFF 合卷网页

一册档案的正反面分两次扫描，补扫的背面页排在卷尾，直接按文件页序交错会配错纸。
本应用把**正面卷**与**背面卷**两个经典 TIFF 分别上传，并为每卷逐页填写纸号，
按**正面卷的纸序**合卷：每张纸先正面页、后背面页，输出可在任意 TIFF 阅读器中
逐页翻阅的多页经典 TIFF。

## 输入约定与保证

- 输入为**每页一条带的 8 位灰度经典 TIFF**（Classic TIFF，魔数 42，32 位偏移）；
- 条带允许**未压缩（compression=1）**或 **PackBits（compression=32773）**；
- 两卷可以使用**不同字节序**（II 小端 / MM 大端），成品统一输出小端；
- 合卷只搬运条带**原始字节**（分块流式拷贝，不解压、不重编码），
  因此成品各页像素与条带字节和源页**逐字节一致**；
- 以下情况页面会说明原因，**不产生成品**：
  - 单卷纸号重号；
  - 缺面（某纸号只有正面或只有背面）；
  - 纸号条数与该卷页数不符；
  - 页目录（IFD）成环；
  - 条带偏移/字节数越界，以及非 8 位灰度、多通道、非单条带、非法压缩等结构问题。

## 快速开始（Docker Compose）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

页面上分别选择两个 TIFF、按本卷页序逐页填写纸号（每行一个或空白分隔），
点击“合卷并下载成品 TIFF”即可。校验失败时返回中文错误说明页。

停止服务：

```bash
docker compose down
```

可调环境变量：`PORT`（默认 8000）、`MAX_UPLOAD_MIB`（默认 384）、`DEBUG`（默认 0）。

## 不用 Docker，直接运行

仅需 Python 3.11+ 标准库，无第三方依赖：

```bash
python -m app.server              # 默认 0.0.0.0:8000
PORT=8011 MAX_UPLOAD_MIB=384 python -m app.server
```

健康检查：`GET /healthz` 返回 `ok`。

## 目录结构

```
app/
  tiff.py      经典 TIFF 目录流式解析与严格结构校验（不读像素）
  merger.py    纸号核对、合卷计划、条带原样流式拷贝与成品写出
  server.py    标准库 HTTP 服务 + 固定小缓冲 multipart 流式解析
tools/
  generate_sample.py  生成 128 MiB 异序样例、小样、PackBits 样例与坏档
  e2e_check.py        通过 HTTP 的端到端校验（含各类错误输入）
  verify_merged.py    成品逐页条带字节 SHA-256 流式比对
  measure_rss.py      测量服务处理 128 MiB 样例时的峰值 RSS 增量
tests/
  test_tiff.py        解析/校验/合卷单元测试（python tests/test_tiff.py）
```

## 内存设计与实测

所有大文件路径都是流式的，服务进程任何时刻都不持有整页像素：

1. multipart 上传在边界状态机里以 64 KiB 缓冲边解析边写入临时目录
   （Compose 中挂为 tmpfs），文件内容不进内存；
2. TIFF 解析只读取头部/IFD/标签标量，条带内容完全不读；
3. 合卷时条带按 64 KiB 块在两个源文件与成品文件之间拷贝；
4. HTTP 响应同样按 64 KiB 块回传。

在两卷合计 **128 MiB** 条带负载的异序样例上实测：

```
空闲 RSS 基线：约 20.1 MiB
处理期峰值 RSS：约 20.5 MiB
峰值 − 空闲基线：约 0.4 MiB（预算 32 MiB）
```

复现：

```bash
python tools/generate_sample.py --mode full --out /tmp/sample128
python tools/measure_rss.py --sample-dir /tmp/sample128 --port 8020
python tools/verify_merged.py --merged /tmp/sample128/merged.tif \
    --front /tmp/sample128/front.tif --back /tmp/sample128/back.tif \
    --manifest /tmp/sample128/manifest.json
```

## 样例说明

`generate_sample.py` 生成的 128 MiB 样例：每卷 64 页、每页 1024×1024 8 位灰度，
正面卷小端、纸号 1..64；背面卷**大端**且按固定洗牌异序排列（模拟补扫页排到卷尾）。
同纸号的正/背页像素内容不同，可直接验证没有配错纸。`manifest.json` 记录逐页纸号
与期望成品顺序。

```bash
python tools/generate_sample.py --mode tiny     # 3 页小样，便于快速手工验证
python tools/generate_sample.py --mode packbits # 3 页 PackBits 小样
python tools/generate_sample.py --mode bad      # IFD 成环 / 条带越界坏档
```

## 测试

```bash
python tests/test_tiff.py        # 单元测试（解析、坏档、纸号规则、字节一致性）
# 端到端（先启动服务）：
python tools/e2e_check.py --base-url http://127.0.0.1:8000 \
    --front /tmp/smoke/front.tif --back /tmp/smoke/back.tif \
    --manifest /tmp/smoke/manifest.json --bad-dir /tmp/smoke/bad
```
