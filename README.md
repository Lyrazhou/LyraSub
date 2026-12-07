# 《弦字幕 Plus》（LyraSub Plus）v261206A 源码包

本归档保存《弦字幕 Plus》（LyraSub Plus）v261206A 的可维护源码、测试、Windows 安装脚本、构建工具和操作文档。基础版在任何对比或引用中统一写作 **《弦字幕（LyraSub）》**。

## v261206A 更新

修复术语表输入窗口行高过小、文字几乎看不见的问题。专名表、翻译术语表和专名校正预览统一使用 15px 字体、48px 行高和 4px 单元格垂直内边距；类别下拉框最小高度为 34px，字体为 15px，不再被压扁成省略号。此次修复只覆盖术语表对话框，不改变主界面密集表格的 13px 全局样式。

专名匹配、翻译术语三级约束、工程 schema 7、CSV 导入导出和锚点时间范围保持均不变；旧工程可以直接打开。

## v261205A 功能基线

新增识别后的“专名与术语”工作流。用户可登记人名、地名和专名的标准写法及常见误识别写法；识别完成后自动把误写替换为标准写法，并保持词级/字级锚点的原始时间范围。专名表支持新增、编辑、删除和 CSV 导入导出，可关闭自动校正；手动校正前会先显示替换预览。已有字幕条目时只替换文字，不重建锚点。

翻译页新增“术语与固定译法”和“简体中文（Simplified Chinese）”目标语言。识别阶段的专名会自动出现在翻译术语表中，用户可按目标语言填写建议译法、勾选固定译法，或只标记为人名/地名由模型音译；可一键生成无声调拼音建议（如“石头”→“ShiTou”）。翻译时术语表会注入提示词，完成后校验固定/建议译法并列出未命中的字幕，不静默改动译文。选择简体中文时，LLM 译文会自动转换为简体。

工程文件 schema 升级到 7，旧工程自动兼容；专名表随 `.lyrasub` 工程保存。

## 继承的功能与修复

v261205A 基于 v261127A，保留 NSIS 安装器中文字与快捷方式名称修复、`HH:MM:SS.mmm` 毫秒时间码编辑及相邻字幕 ±1ms 快捷操作和越界保护、识别模块 DLL 搜索目录注册与冻结运行时自检。项目模型与工程用户数据保持原有安装兼容性。

## 本包包含

| 内容 | 说明 |
|---|---|
| `src/` | 应用核心源码，包括主界面、工程、音视频识别、专名表、LLM、翻译、SRT 与分段合并逻辑。 |
| `tests/` | 单元测试和 Qt 离屏界面回归测试。 |
| `.github/workflows/windows-installer.yml` | Windows x64 完整安装程序构建、静默安装、识别组件和中文快捷方式检查工作流。 |
| `installer/` | NSIS 完整安装程序脚本。 |
| `tools/` | Windows 应用目录构建与补丁工具。 |
| `docs/` | 完整操作说明、快速指南、版本对比、宣传文案和源码归档说明；v261206A 完整操作说明见 `docs/261206A_弦字幕Plus完整操作说明书.md`，术语表修复说明见 `docs/261206A_术语表界面可读性修复说明.md`，v261205A 专名表与翻译术语说明见 `docs/261205A_专名表与翻译术语说明.md`。 |
| `run_lyrasub.py`、`pyproject.toml` | 启动入口和项目质量配置。 |

## 排除内容

编译 EXE、`dist/`、`build-win/`、`build-spec/`、Wine 前缀、Python 缓存、测试缓存、本地识别模型和真实 API 密钥不进入源码 ZIP。识别模型由用户在软件启动后按需下载。`release/*.exe` 不再提交到仓库，安装包只作为 GitHub Release 附件分发。

## 质量验证

```bash
ruff check src tests
ruff format --check src tests
QT_QPA_PLATFORM=offscreen pytest -q
```

当前修改的 Linux 离屏环境测试与静态检查须通过。Windows 安装程序由 Windows x64 runner 构建，并验证 NSIS 源码 UTF-8 BOM、冻结应用目录及静默安装目录的识别依赖导入、快捷方式中文文件名、卸载注册表显示名、PE 文件、安装后 manifest 和应用启动。任一失败都阻止发布。

## Windows x64 构建

GitHub Actions 可手动运行 `Windows x64 installer`，或在 `main` 更新后自动运行。构建与安装验证全部成功后，由维护者手动打 tag `v261206A`、创建 GitHub Release，并附加安装包、源码归档、说明文档和 SHA256SUMS；Actions 本身不自动创建 Release。

若在 Windows x64 环境自行构建，先运行 `tools/build_windows_app.sh` 所实现的等效 PyInstaller 收集步骤，再从 `installer/` 使用 NSIS 编译 `setup.nsi`。安装路径与用户数据路径保持原有兼容性，安装器不主动清除用户模型目录。

> 本工具由天琴工作室（Lyra Studio）出品 · 海舟（Lyrazhou）制作
> Email: fantasyland@163.com
