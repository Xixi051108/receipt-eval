# 小票核对

## 当前运行版本（ReceiptEval-1.4）

本版改进本地 OCR 的文本解析规则，不更换 OCR 模型、不重新训练模型、不调用视觉接口。逐项修改内容、原因、作用和验证见 [版本迭代记录.md](版本迭代记录.md)。`1.2` 的原始报告和备份保留，不用新结果覆盖旧结果。

- 按实际表头识别商品、数量、单价和金额列，支持单价/数量换序、成交价/实价及无子表的写法；没有表头时不猜列名。条码不当数量，商品明细拆成相邻两行时按上下文拼接，缺失金额或无法确认列义时保留为空并影响完整标志。
- 金额标签要求行首、空白或标点边界，区分应付、实收和找零；日期支持常见带时间的日期格式，非法日期仍留空。原 OCR 文本中的数字不改写、不按乘法补金额。
- 合成测试集本地 OCR 已在本版规则下重新运行，160 张测试报告位于 `runs/report_ocr_13/`，执行失败 0 张；总额、日期和可评分行金额全部命中，整票完整提取仍为 101/160。真实 300 张的 `1.3` 结果为既有 OCR 文本的离线重解析诊断，位于 `runs/ocr13_real_diagnostic.json`，不是重新识别或正式人工复核成绩。

## 2026-12-24 逻辑修正（ReceiptEval-1.1）

当前已修正数值等价评分、空单价解析、称重计价条件不明时的处理，以及未复核真值的评测入口。详细处理逻辑见 `../数据/处理思路.md`。

- `convert_cervir.py` 现在导出待复核草稿，不再推导票面行金额、不以差额伪造优惠、不自动赋予正常标签或复核状态，也不按金额自洽筛掉难样本。当前草稿位于 `../数据/修订/manifest.jsonl`，尚不能直接用于正式评测。
- 新版完整率按Decimal数值等价比较；严格字符串口径另存为 `complete_success_strict`。缺少独立真值时对应指标为空，同时报告可评分分母；识别失败仍计入有真值的分母。
- 默认称重计价条件为未知，乘法差额保留供复核；已明确采用标准分位乘法时，可调用 `check(receipt, line_pricing="standard")`。合成实验使用已知标准条件。
- 原始识别、缓存、旧冻结文件和报告均保留。旧版核心代码备份在工作区 `.build/logic-v1/`。1.1实现与旧冻结摘要不一致是预期行为；不能改写旧摘要绕过校验，也不能将旧检查点直接冒充新版实验。
- 下文原有复现说明中的旧结果目录属于归档。新正式实验须先完成真实标注及分组复核，建立新的冻结文件和结果目录。无需据不可靠真值调参或重新请求API。

1.1 版的合成测试集本地 OCR 报告位于 `runs/report_ocr_11/`。真实票的部分参考标注及 60 张原图整票复评分见 `../数据/修订/README.md`，工作台可选择 `report_review_60` 查看抽样报告。

上传中文购物小票，提取明细，检查金额关系，导出 JSON／CSV。采用学校 Qwen3VL 接口，传统对照使用本地 RapidOCR。学校接口依据用户提供的《Qwen3VL-8B_API接口文档v1.0》和《Qwen3VL-32B_API接口文档_v1.0》适配，未把百炼 Key 与学校 Key 混用。

## 安装与启动

支持 Python 3.11。以下命令在本目录执行；不要把 `.venv` 打包提交。

```powershell
py -3.11 -m venv ..\.venv
..\.venv\Scripts\python.exe -m pip install -r requirements-lock.txt
..\.venv\Scripts\python.exe -m streamlit run app.py
```

默认地址 http://localhost:8501 。本机已安装好环境时，也可双击 `启动.cmd`。首次离线迁移前需完成依赖安装，并在联网环境下运行一次本地 OCR，确认模型资源已缓存。锁定文件包含实际安装通过的依赖版本。

在右上角“模型设置”的密码框输入学校 Key，选择一张已脱敏图片和“视觉模型”，再点击“开始识别并核对”。Key 只用于当前会话，不写入代码、配置或结果文件。也可在本机环境变量中配置 `RECEIPT_API_KEY`；不要把真实值写入聊天、截图、公共仓库或命令示例。首次仅验证一张合成小票。401／403 表示需确认 Key 权限；连接失败时确认校园网或 VPN。**文档列出模型不等于 Key 一定拥有该模型权限。**

学校模型请求地址固定为 `https://apiai.sztu.edu.cn/v1/chat/completions`，默认 `Qwen3VL-8B`，可切换 `Qwen3VL-32B`，区分大小写。使用 Base64 图片、`temperature=0`、`max_tokens=4096`、非流式与 JSON 模式。未附加文本模型的思考开关，以免混用不同模型的参数。

## 功能与数据保存

- 单张识别：本地 OCR 或学校视觉模型；显示原始字段、程序校验、模型自身判断及导出。
- 人工修订：单独保存为 `origin=manual_revision`，不修改自动结果，不允许进入批量指标。
- 历史回放：仅查看已保存的真实识别结果，明确标注为回放；不以人工标注冒充模型输出。
- 实验结果：显示本地 `runs/<报告名>/metrics.json`、图表及失败案例；无结果时不显示虚构数字。
- `private/` 存放单张识别和人工修订，`cache/` 存放视觉模型响应及调用台账，均默认不提交 Git。

模型响应含小票内容，缓存与结果应同样按个人数据管理。文件不得包含 Key。真实小票先在本机完成遮挡，再送入学校接口。项目不具备发票真伪查验能力。

## 实验复现

附带200张**程序合成**小票：100对正常／异常，其中60对总额矛盾、40对行金额矛盾。模板0—1为开发集40张，模板2—9为测试集160张。配对样本及相同模板不跨集合。生成器固定种子20261221，金额异常实际绘制在图片上。

```powershell
# 已提供合成数据时，无需再次生成；生成器不会覆盖已有数据。
..\.venv\Scripts\python.exe experiment.py validate data/synthetic/manifest.jsonl
..\.venv\Scripts\python.exe -m unittest -v

# 先用开发集调整方案。切换方法/版本必须用新的输出目录。
..\.venv\Scripts\python.exe experiment.py run data/synthetic/manifest.jsonl runs/dev_vlm_new --method vlm --limit 20

# 正式测试前冻结代码、提示词、模型及数据清单。已有frozen.json时不覆盖。
..\.venv\Scripts\python.exe experiment.py freeze data/synthetic/manifest.jsonl frozen_new.json
..\.venv\Scripts\python.exe experiment.py run data/synthetic/manifest.jsonl runs/test_ocr_new --method ocr --split test --limit 160 --frozen frozen_new.json
..\.venv\Scripts\python.exe experiment.py run data/synthetic/manifest.jsonl runs/test_vlm_new --method vlm --split test --limit 160 --max-calls 200 --frozen frozen_new.json

# 合并A与B/C结果；同一(样本,方法)不允许重复。
..\.venv\Scripts\python.exe experiment.py report data/synthetic/manifest.jsonl runs/report_new runs/test_ocr_new runs/test_vlm_new
```

命令行调用需要提前在**本机**配置 `RECEIPT_API_KEY`。未配置时不会调用接口。UI密码框与命令行环境互不传递。

`--method ocr`运行A，`--method vlm`一次提取生成B和C，`--method all`运行全部。B/C复用同一份字段，原始字段指标应相同。`--max-calls`是当前缓存目录台账累计上限，默认20，包括失败尝试。它不代表学校配额或金额上限；更换输出目录不会重置调用台账。先跑20张，确认权限、速度、实际额度后再提高限额。串行调用，相邻请求至少间隔2秒，可恢复错误最多重试一次，不向其他域名自动跳转。

输出目录逐样本保存检查点，重跑会验证并跳过已有记录，包括单张识别失败记录。重试已记录的单张失败请使用新的实验目录。因缺 Key、401/403 或本机调用上限中断批处理时，当前样本没有失败检查点，修正配置后可在原目录继续。同一图片、模型、提示词和Harness版本复用缓存，不产生新调用。

`frozen.json`锁定代码和数据；如果后续改了实现，使用新的冻结文件和实验目录重跑。不要把改进后的测试结果覆盖旧版结果。report遇到缺失检查点会报错，避免静默排除失败或未完成样本。

## 真实小票与画质实验

现附 CER-VIR 公开数据集的 300 张真实中文小票及对应的 `data/real_cervir/manifest_300.jsonl`，均保留原有测试集划分，不能表述为本组自采。数据来源、行金额推导口径及原始完整清单的缺图范围见 `data/real_cervir/数据说明.md`。

`runs/report_cervir_300` 在相同 300 张上比较 A（本地 OCR）、B（视觉模型判断）、C（视觉模型提取＋程序校验）。结果从随包已有检查点原样选取并重新汇总，没有重新调用 API。VLM 成功 274 张、失败 26 张，失败仍计入各方法的 300 张分母。真实集均为正常票，异常检测能力应结合合成集 `runs/report_full`，不能用真实集宣称异常召回率。

`frozen_cervir_300.json` 在原识别之后建立，仅锁定本次子集汇总的代码、提示词和清单；不代表重新进行了预先冻结的独立实验。两个子集结果目录中的 `provenance.json` 记录原实验目录和检查点摘要，原始配置和结果保留。

如另行采集个人小票，按 `数据规范.md` 复核后存入默认忽略的 `data/real/`。`variants` 支持旋转10°、高斯模糊半径1.5、JPEG质量30，现有300张报告仅含原图，没有完成这些画质实验。输入会在1800×3000边界内等比缩放并重新JPEG编码，参数见engines.py。

## 指标定义

商户和日期先去空白并统一大小写后精确匹配；总金额规范到分后精确匹配。字段指标只统计有可读真值的字段，同时报告各字段分母。行金额F1按金额多重集匹配，重复金额分别计数，不能据此推断商品语义完全正确。完整成功率要求商户、日期、总额正确，商品所有字段、调整项和币种也一致。

金额矛盾为正类，报告Precision/Recall/F1、正常票误报率、信息不足率、错误率及混淆计数；接口失败仍计入样本分母，异常票遇到失败或信息不足计为漏检。空分母输出null，不当成0分或100%。n为图片版本数，base_n为原始小票数。真实与合成、开发与测试、各画质分别统计。

B/C共享提取耗时及usage记录，不能把二者当成两次独立API调用。报告按extraction_id去重成功请求usage；所有失败/重试usage另见cache/calls.jsonl。学校接口单价和费用未知时如实标记未知，不写“0元”。

## 当前提交状态与待完成项

提供运行代码、测试、200张合成图片、300张公开真实小票及随包已有的OCR/VLM结果。新版已重新运行合成测试集的本地 OCR。历史合成测试集的 A/B/C 报告位于 `runs/report_full`，历史真实票的 A/B/C 报告位于 `runs/report_cervir_300`。实时学校 API 的权限和配额仍待用有效 Key 验证。

论文/PPT仍是原有阶段性草稿，尚未同步新增实验结果。最终提交前需依据上述报告更新结论，补齐学校试卷头、成员姓名、分工及数据和代码引用。画质实验尚未完成，不能把计划规模写成实际规模。

参考代码与模型：RapidOCR（Apache-2.0）、ONNX Runtime（MIT）、Qwen3-VL（模型许可证按具体版本核对）。项目未复制API文档或学生包到公开提交目录。开发辅助工具：Codex；开发助手模型精确版本未在本会话界面提供，最终提交时按实际界面补记，不猜测。当前运行 Harness 为 ReceiptEval-1.4（本项目 Python 批处理脚本）。

