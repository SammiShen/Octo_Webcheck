# IPO WebCheck Agent

> AI-powered workflow automation for IPO legal due diligence.
>
> 面向 IPO 法律尽职调查场景的 AI 工作流自动化工具。

---

# 🇬🇧 English

## Overview

IPO WebCheck Agent is an AI-powered workflow automation tool designed for IPO legal due diligence.

It automates repetitive web verification tasks, including judicial document search, enforcement information retrieval, ICP record lookup, screenshot capture, report generation, and AI-generated execution summaries.

The project focuses on improving workflow efficiency rather than replacing legal professionals.

---

## Motivation

During IPO due diligence, legal professionals often spend considerable time performing repetitive web verification for multiple companies.

Typical tasks include:

* Searching judicial documents
* Checking enforcement records
* Verifying ICP registration
* Capturing screenshots
* Recording search results
* Organizing reports

These tasks are repetitive and time-consuming.

This project was developed to automate the workflow while keeping legal review under human supervision.

---

## Features

* Batch company search
* Judicial document search
* Enforcement information search
* CAC search
* MIIT ICP search
* Automatic screenshot capture
* Excel report generation
* AI-generated execution summary
* Gradio graphical interface

---

## Tech Stack

* Python
* Playwright
* Gradio
* Qwen API
* OpenAI SDK

---

## Project Structure

```text
ipo-webcheck-agent/

├── app.py
├── config.py
├── requirements.txt
├── runners/
└── utils/
```

---

## Workflow

1. Input company names
2. Launch browser automation
3. Search official websites
4. Capture screenshots automatically
5. Generate Excel reports
6. Generate AI execution summary

---

## Future Plans

* Support more official websites
* OCR integration
* Smarter report generation
* Docker deployment
* Cross-platform support

---

## Disclaimer

This project is designed for workflow automation only.

It does **not** provide legal advice or legal opinions.

Users remain responsible for reviewing all search results and making legal judgments.

---

# 🇨🇳 中文介绍

## 项目简介

IPO WebCheck Agent 是一个面向 IPO 法律尽职调查场景开发的 AI 工作流自动化工具。

项目通过浏览器自动化与大模型能力，实现企业网络核查流程自动化，包括司法文书检索、执行信息查询、ICP备案查询、截图留存、检索记录生成以及 AI 运行总结生成等功能。

项目定位为**辅助律师提高工作效率**，而非替代律师进行法律判断。

---

## 开发背景

在 IPO 尽职调查过程中，律师需要对大量企业进行网络核查。

这一流程通常包括：

* 裁判文书网检索
* 中国执行信息公开网检索
* 国家网信办信息检索
* 工信部 ICP 备案查询
* 检索截图留存
* 检索记录整理

上述工作重复性高、耗时长，且容易产生机械性劳动。

因此，本项目尝试利用 AI 与浏览器自动化技术，将重复工作自动化，让法律专业人员能够将更多精力投入法律分析与专业判断。

---

## 主要功能

* 企业名称批量输入
* 裁判文书网自动检索
* 中国执行信息公开网自动检索
* 国家网信办自动检索
* 工信部 ICP 自动检索
* 中国证监会官网全文检索
* 中国证监会证券期货市场失信记录查询
* 自动截图
* 自动生成 Excel 检索记录
* AI 自动生成运行总结
* Gradio 图形界面

---

## 技术栈

* Python
* Playwright
* Gradio
* Qwen API
* OpenAI SDK

---

## 项目目标

利用 AI 与浏览器自动化技术，减少 IPO 网络核查过程中的重复劳动，提高法律工作流程效率。

项目重点在于**工作流自动化（Workflow Automation）**，而非法律意见生成。

---

## 后续计划

* 支持更多官方网站
* OCR 自动识别
* 更智能的报告生成
* Docker 部署
* 跨平台支持

---

## 企业核查工作台界面

Gradio 页面入口为 `app.py`。界面采用左侧品牌导航与右侧工作台布局，保留
所有站点的原生 Gradio 输入、按钮、状态框和文件下载组件。主站点由紧凑的
站点按钮组切换；两个信用中国事项位于“更多工具”下拉菜单中。

顶部统计由 `ui_dashboard.py` 负责，只解析公司输入和各 runner 已返回的真实
状态文本。无法确认的数量保持为 0，不生成演示业务数据。统一视觉样式位于
`assets/styles.css`。如需启用正式 Sir Octo 标志，请将已批准的透明 PNG 放在
`assets/sir-octo-logo.png`；未提供时页面显示中性的 `OW` 字母标志。

推荐使用锁文件启动：

```bash
uv sync --frozen
uv run python app.py
```

也可在已安装 `requirements.txt` 依赖的虚拟环境中运行：

```bash
python app.py
```

浏览器会自动打开本地工作台。站点按钮在任务运行时会临时禁用，原业务回调
完成后恢复；状态卡、任务状态、日志和进度只展示该回调实际返回的信息。

---

## 输出命名规则

每个网站的截图保存在以该网站命名的文件夹中。为避免重复运行覆盖旧证据，
批次时间仅放在网站文件夹的上一级，例如：

```text
output/20260807_153000_123456/裁判文书网/
```

每家企业的主截图统一使用 `编号_企业名_网站.png`，例如
`001_甲公司_裁判文书网.png`。编号按照本次输入清单从 `001` 开始。
同一企业、同一网站需要保存多张证据时，第二张起在相同主干后追加必要的证据
类型或页码，例如
`001_甲公司_中国证监会网站_电脑时间现场.png`。Excel、JSON 与 ZIP 属于
批次汇总文件，继续使用能够说明用途的名称，不套用企业截图命名规则。下载
ZIP 解压后会保留网站名文件夹。

---

## 统一的 macOS 系统时间证据

裁判文书网、国家网信办、工信部、信用中国、证监会官网检索和证监会
失信记录查询，均在最终电脑现场截图前把系统指针移动到主显示器顶边，并等待
macOS 菜单栏与右上角本机时间展开，再调用系统原生 `screencapture`。执行
信息公开网采用稳定优先的例外规则：只原样保存当前电脑屏幕，不移动鼠标，
也不调整浏览器窗口大小、位置或页面缩放。裁判文书网只保存电脑屏幕现场
截图，不再生成网页长截图；两个证监会模块仍保留网页长截图和独立电脑现场。
GSXT 只保存网页整页截图，不生成电脑现场截图。

如果指针移动、屏幕录制权限或原生截屏失败，程序不会把网页截图兜底图冒充为
电脑现场证据。首次使用需在「系统设置 → 隐私与安全性 → 屏幕
与系统音频录制」中授权实际运行 Octo 的 Terminal、iTerm、PyCharm 或
VS Code，并彻底退出、重新打开该应用。

---

## 信用中国查询组

信用中国按可配置子项目运行，而不是作为一个不可拆分的网站任务。
当前完整实现“严重失信主体名单查询”和“政府采购严重违法失信行为记录
名单”。配置位于 `config.py`：

Gradio 通过“更多工具”菜单进入这两个独立页签。每个页签只运行自己的查询、生成
自己的证据 ZIP、Excel 和状态汇总；两个模块复用同一个信用中国专用 Google
Chrome 会话和验证码自动续跑状态机，因此同一时间只允许其中一个模块操作页面。

模块先以普通系统进程启动 Google Chrome，再通过仅监听本机的独立 CDP
端口接管页面；启动命令不含 `--no-sandbox` 或 `--enable-automation`。
随后从信用中国首页依次点击“信息公示”和相应查询事项进入目标页，不直接
请求深层 URL。

```python
CREDIT_CHINA_CONFIG = {
    "enabled": True,
    "checks": [
        "serious_dishonest_entities",
        "government_procurement_blacklist",
        # "dishonest_judgment_debtors",
    ],
}
```

标准结果状态：

* `HIT`：结果表格出现与完整检索词一致的主体名称；
* `NO_HIT`：官网明确显示“很抱歉，没有找到您搜索的数据”；
* `QUERY_FAILED`：页面、网络、请求或必要元素发生技术失败；
* `PENDING_MANUAL_REVIEW`：验证码、结果冲突或其他无法可靠判定的状态。

任一已实现查询出现验证码时，批量任务会暂停当前企业最多 5 分钟。
用户只需在 Chrome 中人工输入并提交验证码；Octo 会持续观察验证码弹层和
当前企业结果，在弹层消失且 `HIT`/`NO_HIT` 结果连续稳定后自动续跑，无需
返回 Gradio 点击确认。备用确认与跳过按钮仍保留，用于自动等待异常或验证码
确实无法处理的情况。Octo 不识别、填写或提交验证码；超时或跳过的记录保持
`PENDING_MANUAL_REVIEW`。

`dishonest_judgment_debtors` 映射至已有的 `execution_disclosure` 任务，
同一任务计划内会先去重再执行。

---

## 国家企业信用信息公示系统行政处罚查询

Gradio 的“国家企业信用信息公示系统（行政处罚）”页签使用独立、持久化的
Microsoft Edge 资料目录。Octo 只启动并连接这个专用 Edge，不自动访问 GSXT、
不经搜索引擎跳转，也不自动 reload。用户需要在该 Edge 中自行打开网站、完成
登录或人工验证，并最终停留在显示企业搜索框与查询按钮的查询首页，然后
点击“接管当前 GSXT 页面”。普通方式预先打开、没有调试连接的 Edge 无法被
Octo 安全接管。

接管时接受当前唯一可见的 `www.gsxt.gov.cn` 公共入口，或登录后实际承载查询
首页的 `shiming.gsxt.gov.cn`；无关子域名、其他网站或多个无法唯一确定的
GSXT 标签页均不会被猜选。无论域名为何，页面都必须同时通过标题、正文、企业
搜索框和查询按钮检查。接管成功后，用户再
点击“我已登录，继续查询”，最后启动一批查询。登录确认仅对下一批任务有效；
程序不保存账号密码，也不自动处理登录验证。

Octo 会监听接管后的控制台错误、页面脚本错误、请求失败和 HTTP 4xx/5xx，
并以企业搜索框、相邻查询按钮、正文内容及页面标题共同判断首页是否真正可
操作，不使用 `networkidle` 作为成功依据。若页面停留在
`Environment Checking`、正文空白或关键资源失败，将分别标记为
`ENVIRONMENT_CHECK_FAILED` 或 `PAGE_NOT_READY`，不会当成登录失效、查询
成功或 `NO_HIT`。用户修复或重新打开页面后再次点击“接管当前 GSXT 页面”；
只有状态为 `READY` 后才允许确认登录和启动查询。每次实际接管检查都会在
`output/` 生成包含截图、HTML、JSON和浏览器事件的
`GSXT首页加载诊断_*` 目录及 ZIP。

模块仅在企业完整名称和 18 位统一社会信用代码都能唯一核对时进入详情页。
同名多主体、登录失效、页面结构变化及分页不完整均不会被记为 `NO_HIT`。
进入企业详情页后，程序会依次点击“行政处罚信息”“列入经营异常名录信息”和
“列入严重违法失信名单（黑名单）信息”，使三个板块共同出现在企业详情长截图
中。行政处罚的结果判定和分页证据规则保持不变；任一入口
无法唯一定位时，任务会转为人工复核，不会在板块缺失时继续生成成功结果。
提交企业查询后若出现可见验证码，批量任务会暂停当前企业最多 5 分钟。用户需
在 GSXT 专用 Edge 中人工完成；Octo 会持续检查验证码是否已经消失，并在
结果页和主体列表稳定出现后自动继续，无需返回 Gradio 点击确认。验证码超时
未消失时，当前企业标记为 `PENDING_MANUAL_REVIEW`，并停止本批剩余企业；
验证码仍显示时不会解析主体，也不会把验证码现场误记为主体不明确。Octo
不识别、填写或绕过验证码。
每个已确认主体只保存一张带独立证据头（查询事项、企业名称、查询时间、当前
页面 URL）的企业详情整页截图，行政处罚板块和另外两个板块都在其中；不再
单独裁切行政处罚板块，也不生成电脑时间现场截图。
存在多页处罚记录时，第 1 页即上述整页截图，之后每翻一页再保存一张整页
截图，并在 Excel 与 JSON 中记录总条数、总页数和实际保存页数。
每查完一家会随机停顿 5～10 秒再查下一家，避免被官网判为高频访问。若官网
拒绝查询（结果页空白，通常为 HTTP 400），程序会立即识别为 `SEARCH_REJECTED`
而不是空等超时，冷却约 2 分钟后自动重试当前企业一次；仍被拒绝才暂停批次，
此时建议等待 5～10 分钟再点击「继续」。查询时间写入 ZIP 所在的批次目录、Excel、JSON 与证据头；
截图文件名统一采用“编号_企业名_网站”规则。

---

## 中国证监会网站全文检索

Gradio 的“中国证监会网站”页签使用独立、持久化的系统 Google Chrome
资料目录。点击“打开中国证监会网站”后，Octo 会进入证监会官网，并以
占位文字、可见性和页面位置共同识别首页右上角关键词检索框。每家公司开始前
都会重新进入官方首页，避免上一家企业的搜索状态污染本次证据。

提交搜索后，模块同时兼容官网在新标签页打开结果和当前标签页直接跳转两种
行为。只有结果页属于 `csrc.gov.cn` 官方域、完整企业名称在结果页搜索框中
回显，并且“相关结果 N 个”连续三次保持稳定，才会判定为 `HIT` 或
`NO_HIT`。安全验证、访问频繁、官网系统繁忙及未知页面结构不会被误记为
`NO_HIT`。

每家公司保存网页完整长截图和原始电脑时间现场截图。现场截图前，Octo 会
最大化 Chrome，通过 macOS CoreGraphics 把系统指针移到主显示器顶部，等待
自动隐藏的菜单栏展开，再调用系统原生 `screencapture`，从而保留 Chrome
外框、地址栏及右上角本机时间。若屏幕录制权限、指针移动或截图调用失败，
网页长截图仍会保存，Excel 与 JSON 会明确记录
`SYSTEM_CLOCK_EVIDENCE_CAPTURE_FAILED`。

输出包括证据 ZIP、Excel 台账和标准化 JSON；所有文件共用同一次查询时间。

---

## 中国证监会证券期货市场失信记录查询

Gradio 的“证监会失信记录查询”页签使用另一套独立、持久化的系统 Google
Chrome 资料目录和本机 CDP 端口。点击“打开证监会失信查询平台”后，Octo
进入 `https://neris.csrc.gov.cn/shixinchaxun/`，依据官方表单标签和占位文字
识别“违法违规失信者姓名/名称”，只填写该第一栏；身份证号码/统一社会信用
代码栏会保持为空。

提交搜索后，官网会显示安全验证码。验证码始终由用户在 Chrome 中人工完成；
Octo 不识别、填写、提交或绕过验证码，也不要求用户返回 Gradio 点击确认。
程序最多等待 5 分钟，并持续观察新标签页或当前标签页；只有检测到 URL 已进入
`/shixinchaxun/searchResult`，且 URL 或结果页输入框完整回显当前企业名称时，
才自动继续读取结果。超时记为 `PENDING_MANUAL_REVIEW` 并停止剩余企业。

结果判定规则：

* `NO_HIT`：当前企业结果页明确、可见地显示“无符合条件记录”；
* `HIT`：结果表当前页至少有一行主体名称与输入企业完整一致；
* `PENDING_MANUAL_REVIEW`：有结果但只有相似名称，或官网显示存在记录而表格
  行无法可靠读取；
* `QUERY_FAILED`：非官方域名、官网异常、页面结构变化或结果状态超时。

结果需要连续三次稳定后才会截图。每家公司保存带证据头的网页完整长截图和
原始电脑时间现场截图；现场截图前会将 Chrome 带回主显示器并最大化，再把
鼠标置于屏幕顶部，等待 macOS 菜单栏和右上角系统时间展开。截图权限或窗口
最大化问题会写入 Excel 与 JSON，不会被误判成 `NO_HIT`。

输出包括证据 ZIP、Excel 台账和标准化 JSON；查询时间保留在批次目录、证据
头和台账中，截图文件名统一采用“编号_企业名_网站”规则。

---

## 免责声明

本项目仅用于工作流程自动化。

项目不提供法律意见或法律建议，所有检索结果均需由法律专业人员进行审核并作出判断。
