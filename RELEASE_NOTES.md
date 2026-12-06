# 蛋蛋助手 v0.1.0 · 发行说明

## 绿色免安装版（推荐）

内置 WebView2 固定版运行时与离线模型（Qwen3-1.7B Q4_K_M），解压即用，无需安装 Python / .NET / WebView2，数据全部保存在软件文件夹内。

| 文件 | 大小 | SHA-256 |
| --- | --- | --- |
| `dandanzhushou-green.zip.part01` | 1,400,000,000 字节 | `D51184DB7CE8C8F643E5D5E472AA70BBCB7E9C013173C40A314629C7D290DC10` |
| `dandanzhushou-green.zip.part02` | 1,334,661,160 字节 | `C04F269532C7F4B3E05EEC08A92A4270126BB668D78C0B0E7B72718D5AC5BD9E` |

合并（Windows 命令提示符）：

```bat
copy /b dandanzhushou-green.zip.part01 + dandanzhushou-green.zip.part02 蛋蛋助手绿色版.zip
```

合并后 ZIP 应为 **2,734,661,160 字节**，SHA-256：

```
46ED11BE2BA6D40F718E69B263E9F5B75A9ADA066482551B71D6232985731B52
```

校验示例（PowerShell）：

```powershell
Get-FileHash .\蛋蛋助手绿色版.zip -Algorithm SHA256
```

## 桌面安装版

| 文件 | 大小 | SHA-256 |
| --- | --- | --- |
| `dandanzhushou-Setup-x64.exe` | 237,849,583 字节 | `BAFB34945D47DED46A2302D0DFC0A0500D4AF441CB45EB5F6455F34050C92CD4` |

双击按向导安装（默认装到 `%LOCALAPPDATA%\Programs\蛋蛋助手`，无需管理员）；也支持静默安装：

```powershell
.\dandanzhushou-Setup-x64.exe /VERYSILENT
```

该版本不内置离线模型与网页内核：网页功能使用系统 WebView2，本地大脑首次开启时在线下载模型。

## 使用

1. 解压 `蛋蛋助手绿色版.zip`；
2. 双击 `蛋蛋助手绿色版\蛋蛋助手.exe`；
3. 首次启动勾选两项协议 →「同意并继续」，直接进入主界面；
4. 在「对话」页输入需求，生成计划后点「▶ 立即执行计划」。

详见仓库根目录的《蛋蛋助手绿色版-分发说明.md》。

## 系统要求

- Windows 10 / 11 64 位
- 磁盘约 3 GB
- 内存建议 8 GB：本地大脑加载需约 3 GB 可用内存

## 已知说明

- 首次使用本地大脑需加载模型，视 CPU 约半分钟到一分钟。
- 可用内存低于约 3 GB 时，应用会拒绝加载模型并给出提示（防止频繁换页导致错误规划）；关闭占用内存的程序后重发需求即可重试。
- 程序未做数字签名，个别安全软件可能误报，添加信任即可。
