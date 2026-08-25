# Gigahistoria 便携版 ZIP 使用说明

## 一、准备工作

便携包：

```text
Gigahistoria-Platform-3.1.0-rc1-win-x64.zip
```

这个 ZIP 只包含操作台和运行环境，不包含史料数据库、飞书账号、模型密钥或审核数据。

使用前请准备好现有 Gigahistoria 数据库目录，例如：

```text
D:\Gigahistoria
```

## 二、解压

将 ZIP 完整解压到独立目录，例如：

```text
D:\Tools\Gigahistoria-Platform-3.1.0-rc1-win-x64
```

不要直接在 ZIP 压缩包内运行，也不要把程序解压进业务数据库目录。

## 三、先检查数据库

在解压目录打开 PowerShell，运行：

```powershell
.\GigahistoriaDoctor.exe --home "D:\Gigahistoria"
```

需要保存完整 JSON 报告时运行：

```powershell
.\GigahistoriaDoctor.exe --home "D:\Gigahistoria" --json
```

- 返回 `compatible` 或 `compatible_with_warnings`：可以启动。
- 返回 `incompatible`：先处理报告中的错误，不要执行写入操作。
- Doctor 是只读检查，不会修改数据库。

## 四、启动操作台

推荐在解压目录的地址栏输入 `cmd`，然后运行：

```bat
Start-Gigahistoria.cmd "D:\Gigahistoria"
```

也可以使用 PowerShell 启动脚本：

```powershell
.\Start-Gigahistoria.ps1 -DatabaseHome "D:\Gigahistoria"
```

两个启动器都会先执行 Doctor，检查通过后自动启动操作台并打开浏览器。从网络下载的 ZIP 可能使未签名 PowerShell 脚本被 `RemoteSigned` 策略拦截，此时使用 `.cmd` 启动器。

也可以直接运行 EXE：

```powershell
.\Gigahistoria.exe --home "D:\Gigahistoria"
```

默认地址：

```text
http://127.0.0.1:8765/
```

如端口被占用，可指定其他端口：

```powershell
.\Gigahistoria.exe --home "D:\Gigahistoria" --port 8770 --auto-port
```

## 五、停止操作台

关闭启动操作台的命令行窗口，或在该窗口按 `Ctrl+C`。

不要在操作正在执行时强制关闭程序。应等待后台作业显示完成或失败后再退出。

## 六、飞书和模型配置

首次启动后可进入“系统维护”维护下次启动参数：数据库根目录、离线/飞书模式和飞书表映射
JSON。保存只写入本机 `%LOCALAPPDATA%\Gigahistoria\instance.json`，重启后生效；不会把路径或
飞书映射写进业务数据库。之后可不带数据库参数运行 `Start-Gigahistoria.cmd`。

### 飞书审核

需要推送或拉取飞书审核任务时，本机仍需：

1. 安装 `lark-cli`。
2. 使用试用者自己的飞书账号完成授权，不复制原开发机器的凭据。
3. 使用试用者自己的审核 Base，并配置 ReviewQueue、ReviewBatch、ModelRun 三张表映射。
4. 先检查系统维护中的安装、授权、权限和映射状态，再执行“飞书工作台预检”。

仅检查本地流程时选择“离线试用”。此模式会明确阻止推送、拉取和飞书工作台压缩，不影响
本地数据库、模型生成和完整性校验。平台不会保存飞书 App Secret、访问令牌或账号密码。

### AI 生成

Element、CorpusSegment 和 Relation 的双模型功能需要在操作台中配置模型 API。API Key 不包含在 ZIP 中，填写后由 Windows 当前用户 DPAPI 加密保存；密文不进入数据库备份或诊断包，换电脑或换 Windows 用户需重新填写。

没有网络或模型配置时，仍可使用本地浏览、Doctor 检查和部分非 AI 功能。

### 备份、恢复和诊断

“系统维护”可创建带 SHA-256 文件清单和 SQLite 控制库快照的完整备份。恢复只能生成一个
尚不存在的新数据库目录，不能覆盖当前实例；Doctor 通过后，再把新目录设为下次启动路径。
诊断包只包含环境、结构计数、Doctor 和聚合日志，不包含史料正文、访问令牌、飞书 token 或模型密钥。

未知史料不会再默认归入“文学演绎”，而是标记为“待分类”。它可以进入候选区，但补齐作者、
时代、正式分类、体例和责任类型前不能进入导入批次。

## 七、升级程序

升级时：

1. 停止旧版操作台。
2. 将新版 ZIP 解压到新的程序目录。
3. 使用新版 Doctor 检查原数据库。
4. 检查通过后，用新版程序连接同一个数据库。

不要覆盖或移动业务数据库。删除旧程序目录不会删除数据库。

## 八、校验安装包

当前技术预览包的 SHA256：

```text
94c4dd869ef845c00e547aa7c58ea6aa75235411ed0528d0a97c0418a0d9534d
```

可在 PowerShell 中校验：

```powershell
Get-FileHash .\Gigahistoria-Platform-3.1.0-rc1-win-x64.zip -Algorithm SHA256
```

计算结果应与上述值一致。

## 九、常见问题

### PowerShell 不允许运行启动脚本

优先使用 CMD 启动器：

```bat
Start-Gigahistoria.cmd "D:\Gigahistoria"
```

也可以直接使用 EXE：

```powershell
.\Gigahistoria.exe --home "D:\Gigahistoria"
```

两个 EXE 尚未使用商业代码签名证书，Windows 首次运行时可能提示发布者未知。确认 ZIP 来源及 SHA256 正确后再运行。

### 提示端口被占用

增加 `--auto-port`，或改用其他端口。

### 提示缺少数据库目录

确认 `--home` 指向的是 Gigahistoria 数据库根目录，而不是 ZIP 解压目录或某个子文件夹。

### Doctor 检查不通过

保留 JSON 报告，不要直接执行迁移或删除文件。将报告交给维护人员确认后再处理。
