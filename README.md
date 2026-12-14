# 诉讼可视化

GitHub 完整版 · 2026.12.14-rc.6 · GPL-3.0-only

## 用一个案件开始

将包含 SKILL.md 的技能目录导入支持本地 Python 的助手。告诉助手案件目录和用途，例如“请把这个执行案做成法官版、客户版和律师作战板，先把需要我核定的事实一次列齐”。

支持实名材料和已脱敏材料。用户给出目录即开始，原件保持不变。助手在旁边新建工作区，整理扫描件与文字稿，生成核定单。律师核定后建立冻结版本，输出 PPTX、HTML 和 SVG。新材料进入续版，可对照两个版本的变化。分受众单独交付，律师作战板留在内部。助手使用的模型服务取决于宿主设置。

## 运行环境

使用 CPython 3.12。下列命令在技能目录执行，虚拟环境放在技能与案件目录之外。已有依赖的环境可直接运行自检。

```sh
python3.12 -m venv "$HOME/.litviz-runtime"
"$HOME/.litviz-runtime/bin/python" -m pip install -r requirements.txt
"$HOME/.litviz-runtime/bin/python" -I -B -X utf8 host/litviz_host.py doctor
```

Windows PowerShell

```powershell
py -3.12 -m venv "$HOME\.litviz-runtime"
& "$HOME\.litviz-runtime\Scripts\python.exe" -m pip install -r requirements.txt
& "$HOME\.litviz-runtime\Scripts\python.exe" -I -B -X utf8 host\litviz_host.py doctor
```

在上面自检命令中，将 doctor 替换为 execution demo 和一个新目录即可运行双版本合成示例。首次安装依赖时，pip 使用配置的软件源或本地 wheel 目录。出图命令不下载依赖。若宿主只能展示提示词或不提供执行权限，需要在支持本地文件和 Python 的宿主运行。

## 其他功能

- 已出件的普通直租案走 vis-kit、run、vis-check。原有同案冻结 07 和 TEXT PASS 校验继续生效。可选的直租 HTML 需另装 requirements-html.txt 并提供本机浏览器。执行案件的 HTML 不需要这组依赖。
- 执行案导出 PDF 和 PNG 需要浏览器。正式交付前请复核审阅稿。
- 固定时间轴演示在独立环境中运行，详见 [演示说明](package/references/timeline-demo.md)。旧版冻结四图保留原有 Mac 入口。

使用细节见 [技能说明](SKILL.md)。版权与第三方说明见 [许可](LICENSE)、[来源](LICENSE-PROVENANCE.json) 和 [执行引擎说明](host/execution/THIRD-PARTY-NOTICES.md)。
