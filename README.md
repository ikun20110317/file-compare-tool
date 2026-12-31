# 多文件对比工具

> 欢迎反馈问题。

一个纯本地运行的图形化文件对比工具，用来核对多个备份、副本或同步目录是否一致。指定一个基准目录或文件后，逐文件比较大小与内容，找出缺失、被修改和多出的文件。

- 纯 Python 标准库，无需安装第三方依赖，不联网、不上传文件。
- 支持任意数量目录或单个文件，可添加、删除，固定唯一基准并能即时切换。
- 三档梯度校验：仅比大小、分段抽样 SHA-256、全量 SHA-256；高阶模式会先用抽样梯度预筛，某个来源在低梯度确认差异后就跳过后续高梯度。
- 结果按「不一致 / 缺失 / 不一致或缺失 / 多出 / 一致」分类筛选，支持暂停、继续、终止和进度显示。
- 扫描批次按校验方式和实测耗时动态调整，总进度按扫描阶段与梯度权重平滑显示。
- Windows 提供打包好的 exe；同时支持 macOS、Linux 源码运行。

# Multi-file Comparison Tool

> Feedback is welcome.

A fully local graphical file comparison tool for checking multiple backups, copies, or synchronized folders. It picks one baseline folder or file and compares every file's size and content to find missing, modified, and extra files.

- Pure Python standard library; no third-party dependencies, no network access, no file uploads.
- Any number of folders or individual files, with add/remove and a single switchable baseline.
- Three verification tiers: size only, sampled SHA-256, and full SHA-256; advanced mode samples first, and a source already confirmed different at a lower tier skips the later tiers.
- Results filtered by Differs / Missing / Differs-missing / Extra / Same, with pause, resume, stop, and progress.
- Batch sizes adapt to the hash mode and measured scan time; overall progress is smoothly weighted by scan phase and verification tier.
- A packaged Windows exe is available; source also runs on macOS and Linux.

## 下载与运行

Windows：从 [Releases](https://github.com/ikun20110317/file-compare-tool/releases) 下载 exe，双击运行；该页面同时提供更新记录和附件下载。

源码：使用 Python 3 运行（仅依赖标准库）：
- 中文界面：`python src/v1.0.1/多文件对比工具.py`
- 英文界面：`python src/v1.0.1/file_compare_tool.py`

## Download and run

Windows: download the exe from [Releases](https://github.com/ikun20110317/file-compare-tool/releases) and double-click it; the page also provides the changelog and release assets.

Source: run with Python 3 (standard library only):
- Chinese UI: `python src/v1.0.1/多文件对比工具.py`
- English UI: `python src/v1.0.1/file_compare_tool.py`

## 快速使用

1. 点击「添加路径」并用「浏览...」选择来源；至少两个，目录或单个文件均可。
2. 勾选唯一一个来源的「主」作为基准。
3. 选择校验方式（见下一节）；默认是「不哈希」。
4. 点击「开始对比」。扫描中可暂停、继续或终止；路径输入、浏览、主基准、删除、添加/开始和校验方式控件会被禁用。
5. 结果会逐批出现；可切换分类筛选，点击任意一行查看各来源详情；如有读取失败，结果区上方会显示「读取失败」按钮。
6. 扫描完成后切换「主」会用已扫描数据即时重算；修改路径或校验方式后结果会变为过期，需要重新开始对比。

## Quick start

1. Click **Add path** and use **Browse...** to select sources; at least two are required, and folders or individual files are both supported.
2. Check **Primary** on exactly one source to use as the baseline.
3. Choose a hash mode (see the next section); the default is **No hash**.
4. Click **Start comparison**. Pause, resume or stop during scanning; path inputs, Browse, Primary, Delete, Add/Start and hash-mode controls are disabled.
5. Results appear batch by batch. Use category filters, click any row for per-source details, and use the **Read failures** button above the results when errors are reported.
6. After a scan, changing Primary recomputes instantly from scanned data; changing paths or the hash mode marks the result stale and requires a new comparison.

## 校验方式

| 方式 | 比较内容 | 说明 |
| --- | --- | --- |
| 不哈希 | 文件大小 | 最快，大小相同即视为一致，无法发现等长内容修改 |
| 基础：分段抽样 SHA-256 | 大小相同后，采样开头、中间、结尾的数据块 | 速度快，适合大文件粗筛；也可作为高阶模式的前置预筛 |
| 高阶：全量 SHA-256 | 大小相同后先抽样预筛，抽样一致再通读整个文件 | 最准确，能识别大小相同但内容不同的文件；低梯度已确认差异的来源会跳过后续哈希 |

大小不同会直接判定，不再计算哈希；高阶模式中抽样已确认差异的来源也不再继续全量哈希。空文件按空内容计算 SHA-256。

如何选择：只想快速核对大小用「不哈希」；大文件快速粗筛用「基础」；需要确认内容一致用「高阶」。高阶内部会先用抽样预筛，已确认差异的来源不再做全量哈希。

## Hash modes

| Mode | Compares | Notes |
| --- | --- | --- |
| No hash | File size | Fastest; equal sizes count as the same and equal-length content changes are missed |
| Basic: sampled SHA-256 | After a size match, samples blocks at the start, middle, and end | Fast rough screening for large files; also used as the pre-check in advanced mode |
| Advanced: full SHA-256 | After a size match, samples first; if the sample matches, hashes the whole file | Most accurate; detects equal-size content changes. Sources already confirmed different at lower tiers skip later tiers |

Size differences are reported immediately without hashing; in advanced mode, sources already confirmed different by sampling also skip the full hash. Empty files are hashed as empty content.

How to choose: use No hash for a quick size-only check, Basic for fast rough screening of large files, and Advanced when content identity matters. Advanced samples first, and sources already confirmed different skip the full hash.

## 扫描与显示

- 先枚举基准目录，再按动态批次依次扫描各来源；基准路径每完成一批就立即推送结果，不必等待所有目录扫描完毕；多出文件最后补查。
- 高阶校验按「大小检查 → 抽样 → 全量」逐级进行；某个来源一旦在低梯度确认差异，就不再浪费算力做更高梯度。
- 总进度按「基准枚举 / 基准对比 / 多出枚举 / 多出对比」分阶段加权，对比内部再按大小检查、抽样、全量分梯度加权，并平滑过渡；终止时保留当前部分进度。
- 扫描期间路径输入、浏览、主基准、删除、添加/开始和校验方式控件会禁用；暂停、继续、终止均保留已产生的结果。
- 结果表自动跟随最底部；只有手动滚动才会暂停跟随，滚回底部后恢复。顶部文件信息区固定 2 行、底部状态区固定 3 行，减少界面跳动。

## Scanning and display

- Enumerate the baseline first, then scan sources in adaptive batches; baseline results are pushed as each batch completes, without waiting for all sources to finish; extra files are checked last.
- Advanced verification runs size → sampled hash → full hash; once a source is confirmed different at a lower tier, later tiers are skipped.
- Overall progress weights baseline listing / baseline comparison / extra listing / extra comparison, and within comparison weights stat / sample / full; the bar transitions smoothly. Stopping preserves the current partial progress.
- Path inputs, Browse, baseline, Delete, Add/Start and hash-mode controls are disabled while scanning; pause, resume and stop retain generated results.
- The result table auto-follows the bottom; only manual scrolling pauses it, and returning to the bottom resumes. The top file-info area is fixed at 2 lines and the bottom status area at 3 lines to reduce layout jumps.

## 结果分类

| 分类 | 判定条件 |
| --- | --- |
| 不一致 | 存在大小或内容不同，且没有文件缺失 |
| 缺失 | 基准有、部分来源没有；存在的文件均一致 |
| 不一致/缺失 | 同一文件在部分来源不同，同时在另一些来源完全缺失 |
| 多出 | 基准没有、但某些来源中存在 |
| 一致 | 所有来源与基准均一致 |

表格按类别着色（一致浅绿、缺失浅灰、不一致浅红、多出浅蓝），点击任意行可查看每个来源的状态、大小、修改时间和完整位置。

扫描过程中也可以切换分类筛选；结果表默认不勾选「一致」，需要查看一致项时再勾选。读取失败会显示在结果区上方的「读取失败」按钮中，不中断其他文件。

## Categories

| Category | Condition |
| --- | --- |
| Differs | A size or content difference exists and no file is missing |
| Missing | Present in the baseline but absent from some sources; files that exist all match |
| Differs/missing | The same file differs in some sources while being completely absent in others |
| Extra | Absent from the baseline but present in some sources |
| Same | Every source matches the baseline |

Rows are color-coded (light green Same, light gray Missing, light red Differs, light blue Extra). Click a row to see each source's status, size, modified time, and full location.

You can also switch category filters during scanning; the table does not show **Same** by default, so enable it when needed. Read failures appear in the **Read failures** button above the results and do not interrupt other files.

## 判定说明

- 本工具只读比较，不会修改、移动或删除任何文件。
- 文件按文件夹内部的目录结构和文件名对齐；改名或移动到其他子目录会表现为缺失/多出，不会按内容自动归并。
- 修改时间只在详情中展示，**不参与差异判定**；时间不同但大小、内容一致仍归为一致。
- 「缺失」和「多出」均以唯一基准为准；基准自身没有的文件在基准列显示「—」。
- 无法读取或被占用的文件计入「读取失败」，可在结果区查看明细，不中断其他文件。
- 切换基准时复用已扫描的梯度结果即时重算；被低梯度提前跳过的来源不会自动补算后续高梯度。修改路径或校验方式后需重新开始对比。

## Rules

- The tool only reads files; it never modifies, moves or deletes them.
- Files are aligned by their internal directory structure and name; renaming or moving a file is reported as Missing/Extra rather than merged by content.
- Modified time is shown in details only and does **not** affect classification; a time difference with matching size and content is still Same.
- Missing and Extra are defined relative to the single baseline; files absent from the baseline show "—" in its column.
- Unreadable or locked files are counted under Read failures; view details from the results area without interrupting other files.
- Switching the baseline recomputes instantly from scanned tier results; sources skipped early at a lower tier do not have later tiers recomputed. Changing paths or hash mode requires a new comparison.


> ***关于作者 / About the Author***  
> *作者 / Author：心情复杂 / ikun20110317*  
> *邮箱 / Email：ikunjnsjstm@qq.com*
