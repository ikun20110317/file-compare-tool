[简体中文](#zh) ｜ [English](#en)

<a id="zh"></a>

# 多文件对比工具（Beta）

> 当前为 **Beta 测试版**，功能和界面仍可能调整，欢迎反馈问题。

一个纯本地运行的图形化文件对比工具，用来核对多个备份、副本或同步目录是否一致。指定一个基准目录后，逐文件比较大小与内容，找出缺失、被修改和多出的文件。

- 纯 Python 标准库，无需安装第三方依赖，不联网、不上传文件。
- 支持任意数量目录，可添加、删除，固定唯一基准并能即时切换。
- 三档校验：仅比大小、分段抽样 SHA-256 预筛、全量 SHA-256 指纹。
- 结果按「不一致 / 缺失 / 不一致或缺失 / 多出 / 一致」分类筛选，支持暂停、继续、终止和进度显示。
- Windows 提供打包好的 exe；同时支持 macOS、Linux 源码运行。

## 快速使用

选择至少两个目录（默认两行），勾选其中一个作为「主」基准，点击「开始对比」即可。目录和单个文件都可以作为对比对象。扫描过程中可以暂停、继续或终止；终止后已生成的结果会保留。

## 校验方式

| 方式 | 比较内容 | 说明 |
| --- | --- | --- |
| 不哈希 | 文件大小 | 最快，大小相同即视为一致，无法发现等长内容修改 |
| 基础：分段抽样 SHA-256 | 大小相同后，采样开头、中间、结尾的数据块 | 速度快，适合大文件粗筛；改动落在采样空隙时可能漏检 |
| 高阶：全量 SHA-256 | 大小相同后通读整个文件计算指纹 | 最准确，能识别大小相同但内容不同的文件，大文件更耗时 |

大小不同会直接判定，不再计算哈希；空文件按空内容计算 SHA-256。

## 结果分类

| 分类 | 判定条件 |
| --- | --- |
| 不一致 | 存在大小或内容不同，且没有文件缺失 |
| 缺失 | 基准有、部分来源没有；存在的文件均一致 |
| 不一致/缺失 | 同一文件在部分来源不同，同时在另一些来源完全缺失 |
| 多出 | 基准没有、但某些来源中存在 |
| 一致 | 所有来源与基准均一致 |

表格按类别着色（一致浅绿、缺失浅灰、不一致浅红、多出浅蓝），点击任意行可查看每个来源的状态、大小、修改时间和完整位置。

## 判定说明

- 文件按文件夹内部的目录结构和文件名对齐；改名或移动到其他子目录会表现为缺失/多出，不会按内容自动归并。
- 修改时间只在详情中展示，**不参与差异判定**；时间不同但大小、内容一致仍归为一致。
- 「缺失」和「多出」均以唯一基准为准；基准自身没有的文件在基准列显示「—」。
- 无法读取或被占用的文件计入「读取失败」，可在结果区查看明细，不中断其他文件。
- 切换基准时复用已扫描的文件信息即时重算；修改路径或校验方式后需重新开始对比。

---

<a id="en"></a>

[简体中文](#zh)

# Multi-file Comparison Tool (Beta)

> This is a **Beta** release. Features and the interface may still change; feedback is welcome.

A fully local graphical file comparison tool for checking multiple backups, copies, or synchronized folders. It picks one baseline folder and compares every file's size and content to find missing, modified, and extra files.

- Pure Python standard library; no third-party dependencies, no network access, no file uploads.
- Any number of folders, with add/remove and a single switchable baseline.
- Three hash modes: size only, sampled SHA-256 pre-filter, and full SHA-256 fingerprint.
- Results filtered by Differs / Missing / Differs-missing / Extra / Same, with pause, resume, stop, and progress.
- Packaged exe for Windows; source also runs on macOS and Linux.

## Quick start

Choose at least two folders (two rows are shown by default), check one as the Primary baseline, and click **Start comparison**. Both folders and individual files can be used as comparison targets. Pause, resume, or stop at any time; results produced before stopping are retained.

## Hash modes

| Mode | Compares | Notes |
| --- | --- | --- |
| No hash | File size | Fastest; equal sizes count as the same and equal-length content changes are missed |
| Basic: sampled SHA-256 | After size match, samples blocks at the start, middle, and end | Fast rough screening for large files; a change in an unsampled gap may be missed |
| Advanced: full SHA-256 | After size match, hashes the whole file | Most accurate; detects equal-size content changes, but slower on large files |

Size differences are reported immediately without hashing. Empty files are hashed as empty content.

## Categories

| Category | Condition |
| --- | --- |
| Differs | A size or content difference exists and no file is missing |
| Missing | Present in the baseline but absent from some sources; files that exist all match |
| Differs/missing | The same file differs in some sources while being completely absent in others |
| Extra | Absent from the baseline but present in some sources |
| Same | Every source matches the baseline |

Rows are color-coded (light green Same, light gray Missing, light red Differs, light blue Extra). Click a row to see each source's status, size, modified time, and full location.

## Rules

- Files are aligned by their internal directory structure and name; renaming or moving a file is reported as Missing/Extra rather than merged by content.
- Modified time is shown in details only and does **not** affect classification; a time difference with matching size and content is still Same.
- Missing and Extra are defined relative to the single baseline; files absent from the baseline show "—" in its column.
- Unreadable or locked files are counted under Read failures; view details from the results area without interrupting other files.
- Switching the baseline recomputes instantly from scanned data; changing paths or hash mode requires a new comparison.
