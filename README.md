# AI Bench · 模型评测台

用同一道题比较不同大模型的推理和网页生成能力。AI Bench 在本机浏览器里展示单文件 HTML 作品，你可以逐个试玩，给推理和画面打分，再导出完整榜单。

**[使用手册](AI_Bench%20使用手册.md) · [默认测试题](测试题.txt) · [示例作品](examples/entries/) · [下载源码](https://github.com/chy520lyl-star/AI-Bench/archive/refs/heads/main.zip)**

![AI Bench 示例榜单，展示六件可试玩的 HTML 作品、两项星级和综合排名](docs/leaderboard.jpg)

> 图中的模型、作答和分数仅用于演示。首次启动即可试玩这 6 件作品，无需 API Key。

## 在 Windows 上启动

推荐使用 Python 3.14 和 Microsoft Edge。Windows 上导入作品需要 Python 3.13 及以上版本，Playwright 会调用本机 Edge 生成预览图。

在 PowerShell 中运行以下命令。如果已下载并解压 ZIP，直接在包含 `server.py` 的文件夹里运行最后两行即可。

```powershell
git clone https://github.com/chy520lyl-star/AI-Bench.git
cd AI-Bench
py -3 -m pip install -r requirements.txt
py -3 server.py --open
```

浏览器会自动打开评测台，默认地址为 `http://127.0.0.1:8765/`。端口被占用时以终端显示的地址为准。以后也可以双击 `启动评测台.pyw`。退出时选择 **工具 → 停止服务**，只关闭网页会让服务继续运行。

## 评测自己的作品

1. **导入**。点击 **添加作品**，选择或拖入一个或多个 UTF-8 编码的 `.html` 文件。也可以把文件放在 `entries/` 第一层，再点击 **工具 → 刷新作品**。请将脚本、样式、字体和图像都嵌入 HTML，以便离线预览。
2. **试玩**。点击封面进入作品，按 `Esc` 返回。首次生成封面可能需要几秒。支持按渠道、模型名或文件名搜索。
3. **打分**。推理和画面各 1～10 星，合计满分 20。再点一次已选的星可清空该项。只评一项也会参与排名，导出前请检查待评分的作品。
4. **导出**。等待保存和排名更新后，点击 **导出 CSV**。文件包含当前作品集的完整综合排名，搜索和筛选不会缩小导出范围。

### 在 HTML 中标注作答

在作品的 `<head>` 中加入以下元数据，替换为实际渠道、模型和答案。缺少元数据的作品也可以试玩和评分。

```html
<script type="application/json" id="bench-meta">
{
  "channel": "演示渠道",
  "model": "示例模型",
  "answer_A": 35,
  "answer_B": 35,
  "allocation": [15, 12, 8]
}
</script>
```

在 **工具 → 标准答案设置** 中填写 A、B 的标准值。导出时会单独列出答案正误和格式检查结果，人工总分只取决于两项星级。完整的可运行示例和评分规则见[使用手册](AI_Bench%20使用手册.md)。

## 让多个模型完成同一道题

打开 **自动测评**，按以下步骤创建任务。自动测评负责请求模型和收录作品，星级由评审人填写。

1. 在 **供应商** 中填写供应商文档给出的完整 HTTPS 请求地址和 API Key。选择兼容 OpenAI 的 Chat Completions 或 Responses 协议，点击 **自动获取模型** 或手动输入模型 ID。Responses 支持流式输出，任务卡会显示耗时和已收到的字符数。
2. 在 **测试题** 中检查或替换 [默认题目](测试题.txt)。每次运行会保存一份题目快照，方便试玩时核对。
3. 在 **测试任务** 中为每个模型新建一个任务。可以单独运行，也可以勾选需要运行的任务后批量运行，或一键选中全部可运行任务。定时任务可按本机时间每天运行或按分钟间隔运行，需要服务保持运行。
4. 在 **今日作品** 中查看正常完成并返回完整 HTML 的结果，试玩后打分、导出。

> **费用与数据保留**
>
> 运行任务会把模型名、测试题和 HTML 交付要求发送给所选供应商，可能产生 API 费用。跨日后评测台会清理旧的自动测评目录。如需保留作品、题目和评分，请在当天备份整个 `runs/YYYY-MM-DD/` 目录。CSV 只能保留榜单快照。

## 本地数据与隐私

| 项目根目录下的位置 | 内容 |
| --- | --- |
| `entries/`、`scores.json` | 手动导入的原作、标准答案和人工评分。评分按文件名关联，请一起备份 |
| `providers.json`、`tasks.json`、`题目覆盖.txt` | 本机供应商配置、任务和自定义题目 |
| `previews/`、`runs/` | 封面缓存和按日期存放的自动测评数据 |
| `examples/` | 随仓库提供的独立示例作品和演示评分 |

[.gitignore](.gitignore) 已排除前三行的本机数据。Windows 使用当前用户的 DPAPI 加密保存 API Key，换用户或换电脑后需要重新输入。其他系统会将密钥以明文写入 `providers.json`。请勿分享配置文件。

服务仅监听本机回环地址。离线预览仍会执行作品内的脚本，请只打开可信来源的作品，不要在作品中输入账号或密钥。

## 运行测试

在已安装依赖和 Edge 的 Windows 环境中运行以下命令。测试覆盖数据读写、CSV 导出、本机 HTTP 接口、模型列表、流式响应、任务调度和浏览器操作。

```powershell
py -3 -B -m unittest discover -s tests -v
```

## 许可

本项目采用 [MIT 许可证](LICENSE)。模型图标来自 [LobeHub Icons](https://github.com/lobehub/lobe-icons)，许可文本见 [icons/LICENSE](icons/LICENSE)。
