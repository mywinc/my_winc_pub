# MyWinc 桌面版

[查看发布版本](https://github.com/mywinc/my_winc_pub/releases) · [查看 Windows 构建检查](https://github.com/mywinc/my_winc_pub/actions/workflows/verify.yml)

MyWinc 桌面版的「查看更新」打开本仓库的 Releases 页面。当前尚未发布可下载的软件包。

维护者可以在主分支手动选择一组检查。

| 检查 | 覆盖范围 |
| --- | --- |
| `desktop-settings` | 编辑器设置入口、字体选择和保存、主题、更新链接、中英文界面 |
| `windows-ssh` | 便携 OpenSSH、WPF 窗口和中继程序。使用临时普通用户分别测试密钥登录、密码登录及 SFTP 文件往返 |

运行器通过 GitHub 临时链接读取指定提交，核对提交号和完整 Git 文件树。检查不会发布软件包、截图或原始测试日志。

## 使用版本标签构建

工作流 `candidate.yml` 由正式标签 `vX.Y.Z` 或候选标签 `vX.Y.Z-rc.N` 触发。普通提交和拉取请求不会触发构建。公仓标签指向工作流版本，私仓同名标签锁定源码。构建前会核对私仓的提交、完整 Git 文件树和应用版本。

工作流、标签、日志和临时附件在公仓可见。运行器只上传经 GnuPG 加密的源码和产物，保留一天。每次调度单独生成传输密钥，公仓无需源仓写入权限。发布机负责核对工作流、附件清单和摘要，确认目标仍为私有仓库后才向其上传明文附件。候选版标为预发布，不替换最新正式版。

### 维护者操作

在同级目录检出两个仓库，将复核过的私仓提交打上版本标签并推送。使用配置好系统 pm 代理、gitas、GnuPG 和 Python 3 的 Linux 发布机，在公仓的干净 main 分支操作。确认工作流已与远端同步，设置 `MYWINC_GITAS_ACCOUNT` 和 `tag` 后执行以下命令。

```bash
state="$HOME/.local/state/mywinc-release/$(basename "$PWD")/$tag"
python3 -I -B ci/release.py "$tag" --state "$state"
```

首次调度会检查私仓标签并推送匹配的公仓标签。构建入队后，脚本删除临时的 `SOURCE_ARCHIVE`、`SOURCE_TREE` 和 `TRANSFER_KEY`。如在此之前意外中断，请先核查这三项及公仓标签和运行记录。不要上传状态目录。

全部检查通过后，脚本会在私仓创建草稿，核验每个附件的 SHA-256 后发布，并清理本次构建的公仓密文与本地临时传输密钥。普通账号 SSH 登录测试失败会阻止发布。

等待期间中断，可用同一命令和状态目录继续。工作流修正后要重新构建同一份源码时，使用新目录和递增的尝试编号。以下命令为公仓标签增加 `+ci.2`，保留私仓原版本和之前的构建记录。

```bash
python3 -I -B ci/release.py "$tag" --attempt 2 --state "$state+ci.2"
```
