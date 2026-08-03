# Gigahistoria 工作台

本仓库以私有 GitHub 仓库保存工作流代码、模板、测试和设计文档。史料、生成结果、审核历史、
本地数据库及飞书凭据均不进入 Git。

## 当前运行架构

```text
远程浏览器 -> Tailscale 加密网络 -> 本机操作台 -> 本机脚本与数据库
```

- 本机数据库是业务数据的唯一权威来源。
- 网站和脚本在 `91_scripts` 中运行，不依赖云端数据库。
- GitHub 只负责代码版本管理，不直接运行本机脚本，也不保存任务状态。
- `92_control_plane` 是未启用的公网控制面参考实现。

## 本地飞书映射

真实 Base token 和表 ID 保存在被 Git 忽略的
`.gigahistoria/feishu_tables.json`。公开仓库只提供
`91_scripts/feishu_tables.example.json` 作为结构示例。也可以通过
`GIGAHISTORIA_FEISHU_CONFIG` 指定另一个本地配置路径。

## 启动本机操作台

本机访问：

```powershell
cd D:\Gigahistoria\91_scripts
py -3 gigahistoria_ui.py
```

通过 Tailscale 提供远程访问：

```powershell
cd D:\Gigahistoria\91_scripts
py -3 gigahistoria_ui.py --remote --no-browser --session-hours 8
```

启动器会显示带临时令牌的访问地址。只把该地址发送给本次授权的操作者；停止进程后令牌失效。
不要将端口 `8765` 通过路由器端口映射或公网安全组直接公开。

## 目录

- `90_templates`：本地对象模板。
- `91_scripts`：工作流、飞书审核、本机操作台和测试。
- `92_control_plane`：可选的公网控制面参考实现，当前不部署。
- `docs`：架构、操作和试运行报告。

详细操作见 `91_scripts/README.md` 和 `docs/可视化操作台远程访问说明_20260802.md`。
