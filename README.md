# ReceiptEval

中文购物小票识别与金额校验工作台。项目使用 RapidOCR 和 Qwen3-VL 提取小票信息，通过规则核对商品明细与总额，并支持导出 JSON 和 CSV。

- [代码](代码/)包含应用、识别与校验逻辑、实验脚本和测试。
- [数据](数据/)包含 CER-VIR 训练集、标注和复核记录。运行示例使用的合成小票和 300 张中文小票子集位于 [代码/data](代码/data/)。

## 运行

在仓库根目录用 PowerShell 执行以下命令，需要 Python 3.11。

```powershell
py -3.11 -m venv .venv
cd 代码
..\.venv\Scripts\python.exe -m pip install -r requirements-lock.txt
..\.venv\Scripts\python.exe -m streamlit run app.py
```

安装、模型配置和实验复现见[项目运行说明](代码/README.md)。

## 数据来源

真实小票来自 CSIG 2022 竞赛的 [CER-VIR](https://github.com/jiangxiluning/CER-VIR) 数据集，采用 [CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/) 许可证。仓库中的真实小票子集和派生标注沿用该许可证。整理过程见[数据处理说明](数据/处理思路.md)。
